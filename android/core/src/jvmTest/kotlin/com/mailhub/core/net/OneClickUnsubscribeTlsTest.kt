package com.mailhub.core.net

import com.mailhub.core.imap.TestTls
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.Closeable
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.net.Inet4Address
import java.net.Inet6Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.Proxy
import java.net.ProxySelector
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketAddress
import java.net.SocketTimeoutException
import java.net.URI
import java.security.KeyStore
import java.util.concurrent.CompletableFuture
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference
import javax.net.ssl.ExtendedSSLSession
import javax.net.ssl.SNIHostName
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLException
import javax.net.ssl.SSLServerSocket
import javax.net.ssl.SSLSocket
import javax.net.ssl.SSLSocketFactory
import javax.net.ssl.TrustManagerFactory

/**
 * [OneClickUnsubscribeTransport] 的端到端测试：本地自签名 TLS 桩 + 可注入 DNS，对齐 Python
 * `tests/test_unsubscribe.py` 的 TLS / SNI / SAN / 重定向 / 超时 / 代理用例。
 *
 * 放在 `src/jvmTest`：证书由 [TestTls] 在运行时用 keytool 生成（仓库里不放任何私钥），
 * 这类桌面专用夹具不进设备回放。
 */
class OneClickUnsubscribeTlsTest {

    @Test
    fun pinsTheSingleValidatedAnswerAndSendsTheExactRequestOnlyAfterTls() {
        val server = LocalTlsServer("HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n".toByteArray())
        server.use {
            val calls = AtomicInteger()
            val connected = AtomicReference<InetSocketAddress>()
            val created = AtomicReference<SSLSocket>()
            val dns = UnsubscribeDns { host, port ->
                assertEquals("list.shop.example", host)
                assertEquals(443, port)
                calls.incrementAndGet()
                listOf(InetSocketAddress(LOOPBACK, server.port))
            }
            val transport = OneClickUnsubscribeTransport(
                dns = dns,
                ipValidator = { true },
                sslSocketFactoryProvider = { RecordingFactory(server.clientFactory, created) },
                onTargetConnected = { connected.set(it) },
            )
            val result = transport.execute("https://LIST.SHOP.EXAMPLE/unsub?token=one-use#fragment")
            val observation = server.await()

            assertEquals(204, result.statusCode)
            assertEquals("list.shop.example", result.host)
            assertEquals("一键退订 DNS 只解析一次", 1, calls.get())
            assertTrue("实际连接的就是校验通过的那个 IP", connected.get().address.address.contentEquals(LOOPBACK.address))
            assertEquals(server.port, connected.get().port)
            assertEquals(listOf("list.shop.example"), observation.sniNames)
            assertTrue(observation.protocol, observation.protocol in setOf("TLSv1.2", "TLSv1.3"))
            assertEquals(
                "POST /unsub?token=one-use HTTP/1.1\r\n" +
                    "Host: list.shop.example\r\n" +
                    "User-Agent: MailHub-Unsubscribe/1.0\r\n" +
                    "Content-Type: application/x-www-form-urlencoded\r\n" +
                    "Content-Length: 26\r\n" +
                    "Connection: close\r\n\r\n",
                observation.head,
            )
            assertEquals("List-Unsubscribe=One-Click", observation.body)
            assertEquals(26, OneClickUnsubscribe.ONE_CLICK_BODY_BYTES.size)

            val socket = checkNotNull(created.get())
            assertTrue(
                "只允许 TLSv1.2 及以上：${socket.enabledProtocols.toList()}",
                socket.enabledProtocols.all { it == "TLSv1.2" || it == "TLSv1.3" },
            )
            assertEquals(listOf(SNIHostName("list.shop.example")), socket.sslParameters.serverNames)
        }
    }

    @Test
    fun sanMismatchFailsAfterHandshakeButBeforeAnyHttpBytes() {
        val server = LocalTlsServer(response = byteArrayOf(), mode = Mode.COUNT_BYTES)
        server.use {
            val error = expectUpstream {
                transportFor(server, "other.shop.example").execute("https://other.shop.example/unsub?token=secret-token")
            }
            assertEquals("other.shop.example", error.host)
            assertEquals("TLS 证书或主机名校验失败", error.reason)
            assertFalse(error.message.orEmpty().contains("secret-token"))
            val observation = server.await()
            assertTrue("握手本身成功，失败来自 StrictHostnameVerifier", observation.handshakeCompleted)
            assertEquals(listOf("other.shop.example"), observation.sniNames)
            assertEquals("主机名校验失败时不能发送 HTTP 请求字节", 0, observation.requestBytes)
        }
    }

    @Test
    fun commonNameAloneNeverSatisfiesHostnameVerification() {
        val server = LocalTlsServer(response = byteArrayOf(), mode = Mode.COUNT_BYTES, keystore = CN_ONLY_KEYSTORE)
        server.use {
            val error = expectUpstream {
                transportFor(server, "list.shop.example").execute("https://list.shop.example/unsub?token=cn-only")
            }
            assertEquals("TLS 证书或主机名校验失败", error.reason)
            assertEquals("只靠 CN 匹配不能放行", 0, server.await().requestBytes)
        }
    }

    @Test
    fun untrustedChainFailsDuringHandshakeWithoutSendingRequest() {
        val server = LocalTlsServer(response = byteArrayOf(), mode = Mode.COUNT_BYTES)
        server.use {
            // 不注入测试信任库：用生产默认的系统信任库，自签名证书必须在握手阶段被拒
            val transport = OneClickUnsubscribeTransport(
                dns = { _, _ -> listOf(InetSocketAddress(LOOPBACK, server.port)) },
                ipValidator = { true },
            )
            val error = expectUpstream { transport.execute("https://list.shop.example/unsub?token=untrusted") }
            assertEquals("TLS 证书或主机名校验失败", error.reason)
            assertFalse(error.message.orEmpty().contains("untrusted"))
            val observation = server.await()
            assertFalse(observation.handshakeCompleted)
            assertEquals(0, observation.requestBytes)
        }
    }

    @Test
    fun rejectsRedirectWithoutFollowingLocation() {
        val server = LocalTlsServer(
            "HTTP/1.1 302 Found\r\nLocation: https://elsewhere.example/u?token=redirect-token\r\n\r\n".toByteArray(),
        )
        server.use {
            val error = expectUpstream {
                transportFor(server, "list.shop.example").execute("https://list.shop.example/unsub?token=original-token")
            }
            assertEquals(302, error.statusCode)
            assertEquals("拒绝跟随 HTTP 302 重定向", error.reason)
            assertFalse(error.message.orEmpty().contains("redirect-token"))
            assertFalse(error.message.orEmpty().contains("original-token"))
            assertTrue(server.await().head.startsWith("POST /unsub?token=original-token HTTP/1.1\r\n"))
        }
    }

    @Test
    fun non2xxStatusIsUpstreamFailureWithStatusCode() {
        val server = LocalTlsServer("HTTP/1.1 503 Service Unavailable\r\n\r\n".toByteArray())
        server.use {
            val error = expectUpstream {
                transportFor(server, "list.shop.example").execute("https://list.shop.example/unsub?token=busy")
            }
            assertEquals(503, error.statusCode)
            assertEquals("HTTP 503", error.reason)
            server.await()
        }
    }

    @Test
    fun boundsTheStatusLineReadAndKeepsErrorsTokenFree() {
        val server = LocalTlsServer(("X".repeat(5000) + "\r\n").toByteArray())
        server.use {
            val error = expectUpstream {
                transportFor(server, "list.shop.example").execute("https://list.shop.example/unsub?token=not-in-error")
            }
            assertEquals("上游响应协议异常", error.reason)
            assertFalse(error.message.orEmpty().contains("not-in-error"))
            server.await()
        }
    }

    @Test
    fun silentServerTimesOutWithinTheTotalDeadline() {
        val server = LocalTlsServer(response = byteArrayOf(), mode = Mode.STALL_AFTER_REQUEST)
        server.use {
            val started = System.nanoTime()
            val error = expectTimeout {
                transportFor(server, "list.shop.example", connectTimeoutMs = 1_000, totalTimeoutMs = 1_500)
                    .execute("https://list.shop.example/unsub?token=slow-token")
            }
            val elapsedMs = (System.nanoTime() - started) / 1_000_000
            assertEquals("请求超时", error.reason)
            assertFalse(error.message.orEmpty().contains("slow-token"))
            assertTrue("总超时 1.5s 应及时生效，实际 ${elapsedMs}ms", elapsedMs < 5_000)
        }
    }

    @Test
    fun drippingResponseCannotExtendTheTotalDeadline() {
        // 每 300ms 吐 1 字节：如果超时只按单次 read 计算，12 字节状态行会在约 3.6s 后「成功」
        val server = LocalTlsServer("HTTP/1.1 200 OK\r\n\r\n".toByteArray(), mode = Mode.DRIP)
        server.use {
            val started = System.nanoTime()
            expectTimeout {
                transportFor(server, "list.shop.example", connectTimeoutMs = 1_000, totalTimeoutMs = 1_500)
                    .execute("https://list.shop.example/unsub?token=drip")
            }
            val elapsedMs = (System.nanoTime() - started) / 1_000_000
            assertTrue("总截止时间必须覆盖整个读取过程，实际 ${elapsedMs}ms", elapsedMs < 3_000)
        }
    }

    @Test
    fun interimResponsesAreSkippedLikeHttpcore() {
        val server = LocalTlsServer(
            ("HTTP/1.1 100 Continue\r\n\r\n" +
                "HTTP/1.1 103 Early Hints\r\nLink: </s.css>; rel=preload\r\n\r\n" +
                "HTTP/1.1 200 état OK\r\n\r\n").toByteArray(Charsets.ISO_8859_1),
        )
        server.use {
            val result = transportFor(server, "list.shop.example").execute("https://list.shop.example/u?token=interim")
            assertEquals(200, result.statusCode)
            server.await()
        }
    }

    @Test
    fun byteDripDuringHandshakeIsBoundedByTotalDeadline() {
        // 原始 TCP 服务器：先发 TLS 记录头的第一个字节，再每 300ms 吐 1 字节，单次 read 永远不会超时
        val server = ServerSocket(0, 1, LOOPBACK)
        val dripper = Thread {
            try {
                server.accept().use { client ->
                    val out = client.getOutputStream()
                    out.write(0x16)
                    out.flush()
                    repeat(60) {
                        Thread.sleep(300)
                        out.write(0x03)
                        out.flush()
                    }
                }
            } catch (_: Exception) {
            }
        }.apply {
            isDaemon = true
            start()
        }
        try {
            val transport = OneClickUnsubscribeTransport(
                dns = { _, _ -> listOf(InetSocketAddress(LOOPBACK, server.localPort)) },
                ipValidator = { true },
                connectTimeoutMs = 1_000,
                totalTimeoutMs = 1_500,
            )
            val started = System.nanoTime()
            expectTimeout { transport.execute("https://list.shop.example/u?token=drip-hs") }
            val elapsedMs = (System.nanoTime() - started) / 1_000_000
            assertTrue("看门狗必须在总截止时间附近切断握手，实际 ${elapsedMs}ms", elapsedMs < 3_000)
        } finally {
            server.close()
            dripper.join(1_000)
        }
    }

    @Test
    fun stalledHandshakeTimesOut() {
        val server = LocalTlsServer(response = byteArrayOf(), mode = Mode.STALL_BEFORE_HANDSHAKE)
        server.use {
            val error = expectTimeout {
                transportFor(server, "list.shop.example", connectTimeoutMs = 1_000, totalTimeoutMs = 1_500)
                    .execute("https://list.shop.example/unsub?token=hs")
            }
            assertEquals("list.shop.example", error.host)
        }
    }

    @Test
    fun refusedConnectionExplainsTheProxyTradeoffWithoutToken() {
        val closedPort = ServerSocket(0, 1, LOOPBACK).use { it.localPort }
        val transport = OneClickUnsubscribeTransport(
            dns = { _, _ -> listOf(InetSocketAddress(LOOPBACK, closedPort)) },
            ipValidator = { true },
        )
        val error = expectUpstream { transport.execute("https://list.shop.example/unsub?token=refused") }
        assertTrue(error.reason, error.reason.contains("绕过系统代理"))
        assertTrue(error.reason, error.reason.contains("外部浏览器"))
        assertFalse(error.message.orEmpty().contains("refused"))
    }

    @Test
    fun neverConsultsTheSystemProxySelector() {
        val server = LocalTlsServer("HTTP/1.1 200 OK\r\n\r\n".toByteArray())
        val deadProxyPort = ServerSocket(0, 1, LOOPBACK).use { it.localPort }
        val selectorCalls = AtomicInteger()
        val original = ProxySelector.getDefault()
        ProxySelector.setDefault(object : ProxySelector() {
            override fun select(uri: URI?): List<Proxy> {
                selectorCalls.incrementAndGet()
                return listOf(Proxy(Proxy.Type.SOCKS, InetSocketAddress(LOOPBACK, deadProxyPort)))
            }

            override fun connectFailed(uri: URI?, sa: SocketAddress?, ioe: IOException?) = Unit
        })
        try {
            server.use {
                val result = transportFor(server, "list.shop.example").execute("https://list.shop.example/u?token=proxy")
                assertEquals(200, result.statusCode)
                server.await()
            }
            assertEquals("Proxy.NO_PROXY 直连不得询问系统代理", 0, selectorCalls.get())
            // 对照组：普通 Socket() 会询问同一个代理选择器，证明上面的断言确实能发现回归
            Socket().use { plain ->
                runCatching { plain.connect(InetSocketAddress(LOOPBACK, deadProxyPort), 3_000) }
            }
            assertTrue("对照组应命中代理选择器", selectorCalls.get() > 0)
        } finally {
            ProxySelector.setDefault(original)
        }
    }

    @Test
    fun ipv4MappedAnswerIsUnwrappedBeforeConnecting() {
        val server = LocalTlsServer("HTTP/1.1 200 OK\r\n\r\n".toByteArray())
        server.use {
            val mapped = Inet6Address.getByAddress(
                null,
                byteArrayOf(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, -1, -1, 127, 0, 0, 1),
                null as NetworkInterface?,
            )
            val validated = AtomicReference<InetAddress>()
            val connected = AtomicReference<InetSocketAddress>()
            val transport = OneClickUnsubscribeTransport(
                dns = { _, _ -> listOf(InetSocketAddress(mapped, server.port)) },
                ipValidator = { validated.set(it); true },
                sslSocketFactoryProvider = { server.clientFactory },
                onTargetConnected = { connected.set(it) },
            )
            assertEquals(200, transport.execute("https://list.shop.example/u?token=mapped").statusCode)
            assertTrue("校验器看到的是原始 ::ffff: 记录", validated.get() is Inet6Address)
            val target = checkNotNull(connected.get())
            assertTrue("直连前解包为 IPv4", target.address is Inet4Address)
            assertTrue(target.address.address.contentEquals(LOOPBACK.address))
            server.await()
        }
    }

    @Test
    fun productionValidatorBlocksMappedLoopbackBeforeConnecting() {
        val mapped = Inet6Address.getByAddress(
            null,
            byteArrayOf(0, 0, 0, 0, 0, 0, 0, 0, 0, 0, -1, -1, 127, 0, 0, 1),
            null as NetworkInterface?,
        )
        val connects = AtomicInteger()
        val transport = OneClickUnsubscribeTransport(
            dns = { _, _ -> listOf(InetSocketAddress(mapped, 443)) },
            onTargetConnected = { connects.incrementAndGet() },
        )
        try {
            transport.execute("https://list.shop.example/u?token=mapped-loopback")
            throw AssertionError("::ffff:127.0.0.1 必须被拦截")
        } catch (error: UnsubscribeBlockedException) {
            assertFalse(error.message.orEmpty().contains("mapped-loopback"))
        }
        assertEquals(0, connects.get())
    }

    // ---------------- 夹具 ----------------

    private fun transportFor(
        server: LocalTlsServer,
        host: String,
        connectTimeoutMs: Int = OneClickUnsubscribe.DEFAULT_CONNECT_TIMEOUT_MS,
        totalTimeoutMs: Int = OneClickUnsubscribe.DEFAULT_TOTAL_TIMEOUT_MS,
    ): OneClickUnsubscribeTransport = OneClickUnsubscribeTransport(
        dns = { resolvedHost, _ ->
            assertEquals(host, resolvedHost)
            listOf(InetSocketAddress(LOOPBACK, server.port))
        },
        ipValidator = { true },
        sslSocketFactoryProvider = { server.clientFactory },
        connectTimeoutMs = connectTimeoutMs,
        totalTimeoutMs = totalTimeoutMs,
    )

    private fun expectUpstream(block: () -> Unit): UnsubscribeUpstreamException = try {
        block()
        throw AssertionError("应抛出 UnsubscribeUpstreamException")
    } catch (error: UnsubscribeUpstreamException) {
        error
    }

    private fun expectTimeout(block: () -> Unit): UnsubscribeTimeoutException = try {
        block()
        throw AssertionError("应抛出 UnsubscribeTimeoutException")
    } catch (error: UnsubscribeTimeoutException) {
        error
    }

    /** 记录生产代码创建的 [SSLSocket]，用于断言协议与 SNI 配置。 */
    private class RecordingFactory(
        private val delegate: SSLSocketFactory,
        private val created: AtomicReference<SSLSocket>,
    ) : SSLSocketFactory() {
        override fun getDefaultCipherSuites(): Array<String> = delegate.defaultCipherSuites

        override fun getSupportedCipherSuites(): Array<String> = delegate.supportedCipherSuites

        override fun createSocket(s: Socket?, host: String?, port: Int, autoClose: Boolean): Socket =
            (delegate.createSocket(s, host, port, autoClose) as SSLSocket).also { created.set(it) }

        override fun createSocket(host: String?, port: Int): Socket = throw UnsupportedOperationException()

        override fun createSocket(host: String?, port: Int, localHost: InetAddress?, localPort: Int): Socket =
            throw UnsupportedOperationException()

        override fun createSocket(host: InetAddress?, port: Int): Socket = throw UnsupportedOperationException()

        override fun createSocket(address: InetAddress?, port: Int, localAddress: InetAddress?, localPort: Int): Socket =
            throw UnsupportedOperationException()
    }

    private enum class Mode {
        /** 读完请求头与请求体后回写 response。 */
        READ_REQUEST,

        /** 只统计握手后收到的应用层字节数，不回写。 */
        COUNT_BYTES,

        /** 读完请求后保持沉默，直到客户端断开。 */
        STALL_AFTER_REQUEST,

        /** 读完请求后每 300ms 回写 1 字节。 */
        DRIP,

        /** 只接受 TCP 连接，永远不做 TLS 握手。 */
        STALL_BEFORE_HANDSHAKE,
    }

    private data class Observation(
        val handshakeCompleted: Boolean,
        val sniNames: List<String>,
        val protocol: String,
        val head: String,
        val body: String,
        val requestBytes: Int,
    )

    private class LocalTlsServer(
        private val response: ByteArray,
        private val mode: Mode = Mode.READ_REQUEST,
        keystore: File = LIST_SHOP_KEYSTORE,
    ) : Closeable {
        private val serverContext: SSLContext = TestTls.serverContext(keystore)

        /** 只信任这张自签名证书的客户端工厂（主机名校验仍由生产代码完成）。 */
        val clientFactory: SSLSocketFactory = trustingContext(keystore).socketFactory

        private val server: ServerSocket = if (mode == Mode.STALL_BEFORE_HANDSHAKE) {
            ServerSocket(0, 1, LOOPBACK)
        } else {
            (serverContext.serverSocketFactory.createServerSocket(0, 1, LOOPBACK) as SSLServerSocket).apply {
                enabledProtocols = supportedProtocols.filter { it == "TLSv1.2" || it == "TLSv1.3" }.toTypedArray()
            }
        }
        val port: Int = server.localPort
        private val result = CompletableFuture<Observation>()
        private val thread = Thread(::serve, "unsubscribe-tls-test-server").apply {
            isDaemon = true
            start()
        }

        fun await(): Observation = result.get(10, TimeUnit.SECONDS)

        private fun serve() {
            var client: Socket? = null
            try {
                client = server.accept()
                client.soTimeout = 8_000
                if (mode == Mode.STALL_BEFORE_HANDSHAKE) {
                    drainUntilClosed(client.getInputStream())
                    result.complete(Observation(false, emptyList(), "", "", "", 0))
                    return
                }
                val tls = client as SSLSocket
                try {
                    tls.startHandshake()
                } catch (_: SSLException) {
                    result.complete(Observation(false, emptyList(), "", "", "", 0))
                    return
                }
                val session = tls.session as ExtendedSSLSession
                val names = session.requestedServerNames.filterIsInstance<SNIHostName>().map { it.asciiName }
                val input = tls.inputStream
                if (mode == Mode.COUNT_BYTES) {
                    result.complete(Observation(true, names, session.protocol, "", "", drainUntilClosed(input)))
                    return
                }
                val head = ByteArrayOutputStream()
                var contentLength = 0
                while (true) {
                    val line = readLine(input, head) ?: break
                    if (line.isEmpty()) break
                    if (line.startsWith("Content-Length:", ignoreCase = true)) {
                        contentLength = line.substringAfter(':').trim().toInt()
                    }
                }
                val body = ByteArray(contentLength)
                var read = 0
                while (read < body.size) {
                    val count = input.read(body, read, body.size - read)
                    if (count < 0) break
                    read += count
                }
                val observation = Observation(
                    true,
                    names,
                    session.protocol,
                    head.toString(Charsets.US_ASCII.name()),
                    String(body, 0, read, Charsets.US_ASCII),
                    head.size() + read,
                )
                result.complete(observation)
                when (mode) {
                    Mode.STALL_AFTER_REQUEST -> drainUntilClosed(input)
                    Mode.DRIP -> for (byte in response) {
                        tls.outputStream.write(byte.toInt())
                        tls.outputStream.flush()
                        Thread.sleep(300)
                    }
                    else -> {
                        tls.outputStream.write(response)
                        tls.outputStream.flush()
                    }
                }
            } catch (error: Exception) {
                if (!result.isDone) result.completeExceptionally(error)
            } finally {
                try {
                    client?.close()
                } catch (_: IOException) {
                }
            }
        }

        /** 一直读到对端关闭（或超时），返回读到的字节数。 */
        private fun drainUntilClosed(input: InputStream): Int {
            var total = 0
            val buffer = ByteArray(1024)
            try {
                while (true) {
                    val count = input.read(buffer)
                    if (count < 0) break
                    total += count
                }
            } catch (_: SocketTimeoutException) {
            } catch (_: IOException) {
            }
            return total
        }

        private fun readLine(input: InputStream, output: ByteArrayOutputStream): String? {
            val line = ByteArrayOutputStream()
            while (true) {
                val value = input.read()
                if (value < 0) return if (line.size() == 0) null else line.toString(Charsets.US_ASCII.name())
                output.write(value)
                if (value == '\n'.code) return line.toString(Charsets.US_ASCII.name()).removeSuffix("\r")
                line.write(value)
            }
        }

        override fun close() {
            try {
                server.close()
            } catch (_: IOException) {
            }
            thread.join(10_000)
        }
    }

    private companion object {
        val LOOPBACK: InetAddress = InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1))

        /** SAN 只有 list.shop.example；CN 故意写成无关名字，确认校验只看 SAN。 */
        val LIST_SHOP_KEYSTORE: File by lazy {
            TestTls.generateKeystore(commonName = "unused.test", san = "dns:list.shop.example")
        }

        /** CN 是 list.shop.example，但 SAN 指向别的域名：不允许回退到 CN 放行。 */
        val CN_ONLY_KEYSTORE: File by lazy {
            TestTls.generateKeystore(commonName = "list.shop.example", san = "dns:unrelated.example")
        }

        fun trustingContext(keystore: File): SSLContext {
            val store = KeyStore.getInstance("PKCS12")
            keystore.inputStream().use { store.load(it, TestTls.PASSWORD.toCharArray()) }
            val trust = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm())
            trust.init(store)
            return SSLContext.getInstance("TLS").apply { init(null, trust.trustManagers, null) }
        }
    }
}
