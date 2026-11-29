package com.mailhub.core.api

import com.mailhub.core.Clock
import com.mailhub.core.db.FakeClock
import com.mailhub.core.db.withTempDb
import com.mailhub.core.net.OneClickUnsubscribe
import com.mailhub.core.net.UnsubscribeHttpResult
import com.mailhub.core.net.UnsubscribeThrottle
import com.mailhub.core.net.UnsubscribeTransport
import com.mailhub.core.net.UnsubscribeUpstreamException
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.Collections
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

class UnsubscribeRouteTest {

    @Test
    fun duplicateCallConflictsUntilSuccessIsPersistedThenBecomesIdempotent() {
        val seed = ApiSeed.load("write_seed")
        val entered = CountDownLatch(1)
        val release = CountDownLatch(1)
        val transportCalls = AtomicInteger()
        val transport = UnsubscribeTransport { url ->
            transportCalls.incrementAndGet()
            entered.countDown()
            assertTrue("应释放阻塞的假传输", release.await(5, TimeUnit.SECONDS))
            UnsubscribeHttpResult(200, OneClickUnsubscribe.extractAsciiHost(url))
        }

        withTempDb(FakeClock(seed.now)) { db ->
            seedDatabase(db, seed)
            val api = apiFor(db, seed, unsubscribeTransport = transport)
            val firstResponse = arrayOfNulls<LocalResponse>(1)
            val first = Thread {
                firstResponse[0] = api.handle(unsubscribeRequest(1))
            }
            first.start()
            assertTrue("首个退订请求应进入传输层", entered.await(5, TimeUnit.SECONDS))

            val concurrent = api.handle(unsubscribeRequest(1))
            assertEquals(409, concurrent.status)
            val detail = concurrent.body.jsonObject.getValue("detail").jsonObject
            assertEquals("in_progress", detail.getValue("code").jsonPrimitive.content)

            release.countDown()
            first.join(5_000)
            assertTrue("首个请求线程应结束", !first.isAlive)
            assertEquals(200, checkNotNull(firstResponse[0]).status)
            val repeated = api.handle(unsubscribeRequest(1))
            assertEquals(200, repeated.status)
            assertEquals(true, repeated.body.jsonObject.getValue("already_unsubscribed").jsonPrimitive.content.toBoolean())
            assertEquals("成功后重复请求不再访问上游", 1, transportCalls.get())
        }
    }

    @Test
    fun failuresCoolDownAndGlobalLimitReturnsRetryAfter() {
        val seed = ApiSeed.load("write_seed")
        var now = seed.now
        val clock = Clock { now }
        val calls = AtomicInteger()
        val failing = UnsubscribeTransport { url ->
            calls.incrementAndGet()
            val host = OneClickUnsubscribe.extractAsciiHost(url)
            throw UnsubscribeUpstreamException(host, "HTTP 503", statusCode = 503)
        }

        withTempDb(FakeClock(seed.now)) { db ->
            seedDatabase(db, seed)
            val api = apiFor(
                db,
                seed,
                clock = clock,
                unsubscribeTransport = failing,
                unsubscribeThrottle = UnsubscribeThrottle(clock),
            )
            assertEquals(502, api.handle(unsubscribeRequest(1)).status)
            val cooled = api.handle(unsubscribeRequest(1))
            assertEquals(429, cooled.status)
            assertEquals("10", cooled.headers["Retry-After"])
            assertEquals("失败冷却期间不发送第二次网络请求", 1, calls.get())

            now += 11.0
            assertEquals(502, api.handle(unsubscribeRequest(1)).status)
            assertEquals(2, calls.get())
        }

        val limitedCalls = AtomicInteger()
        val ok = UnsubscribeTransport { url ->
            limitedCalls.incrementAndGet()
            UnsubscribeHttpResult(
                200,
                OneClickUnsubscribe.extractAsciiHost(url),
            )
        }
        val fixedClock = FakeClock(seed.now)
        withTempDb(fixedClock) { db ->
            seedDatabase(db, seed)
            val api = apiFor(
                db,
                seed,
                clock = fixedClock,
                unsubscribeTransport = ok,
                unsubscribeThrottle = UnsubscribeThrottle(fixedClock, maxRequests = 1),
            )
            assertEquals(200, api.handle(unsubscribeRequest(1)).status)
            val limited = api.handle(unsubscribeRequest(9))
            assertEquals(429, limited.status)
            assertEquals("60", limited.headers["Retry-After"])
            assertEquals(1, limitedCalls.get())
        }
    }

    @Test
    fun concurrentRequestsNeverSendASecondPost() {
        // 回归：预检读到的旧行不能让「另一请求刚落库、刚释放占用」之后到达 begin() 的请求再发一次 POST
        val seed = ApiSeed.load("write_seed")
        repeat(15) { round ->
            val calls = AtomicInteger()
            val transport = UnsubscribeTransport { url ->
                calls.incrementAndGet()
                Thread.sleep(15)
                UnsubscribeHttpResult(200, OneClickUnsubscribe.extractAsciiHost(url))
            }
            withTempDb(FakeClock(seed.now)) { db ->
                seedDatabase(db, seed)
                val api = apiFor(db, seed, unsubscribeTransport = transport)
                val start = CountDownLatch(1)
                val statuses = Collections.synchronizedList(mutableListOf<Int>())
                val threads = (1..8).map {
                    Thread {
                        start.await()
                        statuses += api.handle(unsubscribeRequest(1)).status
                    }
                }
                threads.forEach { it.start() }
                start.countDown()
                threads.forEach { it.join(10_000) }
                assertEquals("第 $round 轮：8 个并发请求全部返回", 8, statuses.size)
                assertEquals("第 $round 轮：并发请求只能出站一次", 1, calls.get())
                assertTrue("第 $round 轮：只允许 200 或 409 in_progress：$statuses", statuses.all { it == 200 || it == 409 })
            }
        }
    }

    private fun unsubscribeRequest(id: Int): LocalRequest = LocalRequest(
        method = "POST",
        path = "/api/messages/$id/unsubscribe",
        body = "{\"confirmed\":true}",
    )
}
