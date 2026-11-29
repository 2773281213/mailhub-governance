package com.mailhub.client.ui.screens.detail

import com.mailhub.client.data.model.Account
import com.mailhub.client.data.model.BatchRequest
import com.mailhub.client.data.model.BatchResult
import com.mailhub.client.data.model.CategoryUpdateResult
import com.mailhub.client.data.model.DecisionCurrent
import com.mailhub.client.data.model.DefaultEditableCategories
import com.mailhub.client.data.model.MessageDecisions
import com.mailhub.client.data.model.MessageDetail
import com.mailhub.client.data.model.Meta
import com.mailhub.client.data.model.UnsubscribeResult
import com.mailhub.client.data.net.ApiError
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestCoroutineScheduler
import kotlinx.coroutines.test.advanceUntilIdle
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.test.setMain
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

/**
 * 详情页状态机：打开即标已读、受保护邮件的两步删除、风险邮件的链接禁用。
 * 网关换成假实现，直接断言 batch 请求里的 ids 与 override_protection。
 */
@OptIn(ExperimentalCoroutinesApi::class)
class DetailViewModelTest {

    private val scheduler = TestCoroutineScheduler()
    private val dispatcher = StandardTestDispatcher(scheduler)

    @Before
    fun setUp() {
        Dispatchers.setMain(dispatcher)
    }

    @After
    fun tearDown() {
        Dispatchers.resetMain()
    }

    /** 假网关：记录 batch 与详情请求；第一次删除返回 403 + protected。 */
    private class FakeDetailGateway(private val detail: MessageDetail) : DetailGateway {

        val batches = mutableListOf<BatchRequest>()
        val messageCalls = mutableListOf<Pair<Long, Boolean>>()
        val categoryCalls = mutableListOf<Triple<Long, String, Boolean>>()
        val decisionCalls = mutableListOf<Long>()
        val unsubscribeCalls = mutableListOf<Pair<Long, Boolean>>()

        /** 默认：不带 override_protection 的删除被安全策略拦下，带上之后成功。 */
        var batchResult: (BatchRequest) -> Result<BatchResult> = { request ->
            if (request.action == "delete" && !request.overrideProtection) {
                Result.failure(ApiError.Forbidden("这是受保护邮件", protected = true))
            } else {
                Result.success(BatchResult(ok = true, count = request.ids.size))
            }
        }

        var categoryResult: (Long, String, Boolean) -> Result<CategoryUpdateResult> =
            { id, category, clearRisk ->
                val tier = if (category == "账单") "重要" else ""
                val display = if (category == "账单") "重要账单" else category
                val risk = if (clearRisk && category != "可疑") "none" else detail.riskLevel
                Result.success(
                    CategoryUpdateResult(
                        ok = true,
                        id = id,
                        category = category,
                        billTier = tier,
                        displayCategory = display,
                        riskLevel = risk,
                        auditId = 77L,
                    ),
                )
            }

        var decisionsResult: (Long) -> Result<MessageDecisions> = { id ->
            Result.success(
                MessageDecisions(
                    messageId = id,
                    current = DecisionCurrent(id = id, category = detail.category),
                    decisions = sampleDecisions(),
                ),
            )
        }

        var unsubscribeResult: (Long, Boolean) -> Result<UnsubscribeResult> = { id, _ ->
            Result.success(
                UnsubscribeResult(
                    ok = true,
                    id = id,
                    unsubscribedTs = 1792468800.0,
                    host = "list.example.com",
                ),
            )
        }

        /** 按 id 返回详情；默认所有 id 都返回构造时给的那封。 */
        var detailFor: (Long) -> MessageDetail = { detail }

        /** 非空时退订请求挂起到它完成，用来模拟耗时的直连。 */
        var unsubscribeGate: CompletableDeferred<Unit>? = null

        override suspend fun message(id: Long, markRead: Boolean): Result<MessageDetail> {
            messageCalls += id to markRead
            return Result.success(detailFor(id))
        }

        override suspend fun meta(): Result<Meta> = Result.success(
            Meta(
                categories = DefaultEditableCategories,
                displayCategories = DetailFixtureCategories,
            ),
        )

        override suspend fun accounts(): Result<List<Account>> = Result.success(DetailFixtureAccounts)

        override suspend fun batch(request: BatchRequest): Result<BatchResult> {
            batches += request
            return batchResult(request)
        }

        override suspend fun unsubscribe(id: Long, confirmed: Boolean): Result<UnsubscribeResult> {
            unsubscribeCalls += id to confirmed
            unsubscribeGate?.await()
            return unsubscribeResult(id, confirmed)
        }

        override suspend fun updateCategory(
            id: Long,
            category: String,
            clearRisk: Boolean,
        ): Result<CategoryUpdateResult> {
            categoryCalls += Triple(id, category, clearRisk)
            return categoryResult(id, category, clearRisk)
        }

        override suspend fun decisions(id: Long): Result<MessageDecisions> {
            decisionCalls += id
            return decisionsResult(id)
        }
    }

    @Test
    fun openingMarksTheMessageRead() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(plainDetail().copy(unread = 1))
        val viewModel = DetailViewModel(gateway)

        viewModel.onEnter(91)
        advanceUntilIdle()

        // 打开详情必须带上 markRead = true
        assertEquals(listOf(91L to true), gateway.messageCalls)
        assertFalse(viewModel.state.value.loading)
        assertEquals(91L, viewModel.state.value.message?.id)
        // 原件未读，读完要通知外壳把收件箱那一行改成已读
        assertTrue(viewModel.state.value.markedRead)
    }

    @Test
    fun protectedDeleteAsksFirstThenRetriesWithOverride() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(plainDetail())
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(91)
        advanceUntilIdle()

        viewModel.onEvent(DetailEvent.RequestDelete)
        assertTrue(viewModel.state.value.confirmingDelete)
        viewModel.onEvent(DetailEvent.ConfirmDelete)
        advanceUntilIdle()

        val first = gateway.batches.single()
        assertEquals("第一次只带这一封", listOf(91L), first.ids)
        assertEquals("delete", first.action)
        assertFalse(first.overrideProtection)
        // 403 + protected → 弹受保护邮件的二次确认，还没算删掉
        assertTrue(viewModel.state.value.confirmingProtected)
        assertFalse(viewModel.state.value.deleted)

        viewModel.onEvent(DetailEvent.ConfirmProtectedDelete)
        advanceUntilIdle()

        assertEquals(2, gateway.batches.size)
        val second = gateway.batches[1]
        assertEquals("确认后也只带这一封", listOf(91L), second.ids)
        assertEquals("delete", second.action)
        assertTrue("确认后重发必须带 override_protection", second.overrideProtection)
        assertTrue(viewModel.state.value.deleted)
        assertFalse(viewModel.state.value.deleting)
    }

    @Test
    fun forbiddenWithoutProtectedFlagShowsNoticeInsteadOfConfirming() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(plainDetail())
        gateway.batchResult = { Result.failure(ApiError.Forbidden("没有权限", protected = false)) }
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(91)
        advanceUntilIdle()

        viewModel.onEvent(DetailEvent.RequestDelete)
        viewModel.onEvent(DetailEvent.ConfirmDelete)
        advanceUntilIdle()

        assertFalse(viewModel.state.value.confirmingProtected)
        assertFalse(viewModel.state.value.deleted)
        assertEquals("没有权限", viewModel.state.value.notice)
    }

    @Test
    fun markingUnreadSendsOneIdAndFlagsTheShell() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(plainDetail())
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(91)
        advanceUntilIdle()

        viewModel.onEvent(DetailEvent.MarkUnread)
        advanceUntilIdle()

        val request = gateway.batches.single()
        assertEquals(listOf(91L), request.ids)
        assertEquals("unread", request.action)
        assertTrue(request.confirmed)
        assertTrue(viewModel.state.value.markedUnread)
        assertEquals(1, viewModel.state.value.message?.unread)
    }

    @Test
    fun riskyMailBlocksLinksWithNotice() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(riskyDetail())
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(42)
        advanceUntilIdle()

        viewModel.onEvent(DetailEvent.TapLink("https://paypa1-secure.example/verify"))

        assertEquals(RiskyLinkBlockedText, viewModel.state.value.notice)
        assertNull("风险邮件不弹浏览器确认框", viewModel.state.value.pendingLink)
    }

    @Test
    fun safeMailAsksBeforeOpeningTheLinkInTheBrowser() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(plainDetail())
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(91)
        advanceUntilIdle()

        viewModel.onEvent(DetailEvent.TapLink("https://mailhub.dev/changelog"))
        assertEquals("https://mailhub.dev/changelog", viewModel.state.value.pendingLink)

        viewModel.onEvent(DetailEvent.ConfirmOpenLink)
        assertEquals("https://mailhub.dev/changelog", viewModel.state.value.linkToOpen)
        assertNull(viewModel.state.value.pendingLink)

        // 页面层打开浏览器后清掉一次性信号
        viewModel.clearOpenedLink()
        assertNull(viewModel.state.value.linkToOpen)
    }

    @Test
    fun showingExternalImagesOnlyAffectsThisMessage() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(plainDetail())
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(91)
        advanceUntilIdle()

        assertFalse(viewModel.state.value.showExternalImages)
        viewModel.onEvent(DetailEvent.ShowExternalImages)
        assertTrue(viewModel.state.value.showExternalImages)
    }

    @Test
    fun categoryCorrectionUpdatesDetailClearsRiskAndNotifiesShell() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(riskyDetail())
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(42)
        advanceUntilIdle()

        viewModel.onEvent(DetailEvent.ToggleCategoryEditor)
        assertTrue(viewModel.state.value.editingCategory)
        assertEquals("可疑", viewModel.state.value.selectedCategory)

        // 仍为「可疑」时不允许勾上清除风险；改选「安全」后可清除风险
        viewModel.onEvent(DetailEvent.SetClearRisk(true))
        assertFalse(viewModel.state.value.clearRisk)
        viewModel.onEvent(DetailEvent.SelectCategory("安全"))
        viewModel.onEvent(DetailEvent.SetClearRisk(true))
        assertTrue(viewModel.state.value.clearRisk)

        // 再切回「可疑」必须自动复位 clearRisk
        viewModel.onEvent(DetailEvent.SelectCategory("可疑"))
        assertFalse(viewModel.state.value.clearRisk)

        // 选「账单」并勾选清除风险后提交
        viewModel.onEvent(DetailEvent.SelectCategory("账单"))
        viewModel.onEvent(DetailEvent.SetClearRisk(true))
        viewModel.onEvent(DetailEvent.SubmitCategory)
        advanceUntilIdle()

        assertEquals(listOf(Triple(42L, "账单", true)), gateway.categoryCalls)
        val state = viewModel.state.value
        assertFalse(state.editingCategory)
        assertFalse(state.updatingCategory)
        assertEquals("账单", state.message?.category)
        assertEquals("重要", state.message?.billTier)
        assertEquals("重要账单", state.message?.displayCategory)
        assertEquals("none", state.message?.riskLevel)
        assertEquals("", state.message?.riskReasons)
        assertEquals("户部", state.message?.governanceMinistry)
        assertEquals("已改为「重要账单」", state.notice)
        assertEquals(
            CategorySyncUpdate(42L, "账单", "重要", "重要账单", "none"),
            state.categoryUpdated,
        )

        viewModel.clearCategoryUpdated()
        assertNull(viewModel.state.value.categoryUpdated)
    }

    @Test
    fun decisionsLoadLazilyOnceOnFirstExpand() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(plainDetail())
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(91)
        advanceUntilIdle()

        assertTrue("未展开时不提前请求裁决轨迹", gateway.decisionCalls.isEmpty())

        viewModel.onEvent(DetailEvent.ToggleDecisions)
        advanceUntilIdle()
        assertTrue(viewModel.state.value.decisionsExpanded)
        assertTrue(viewModel.state.value.decisionsLoaded)
        assertEquals(2, viewModel.state.value.decisions.size)
        assertEquals(listOf(91L), gateway.decisionCalls)

        // 收起再展开不重复发请求
        viewModel.onEvent(DetailEvent.ToggleDecisions)
        assertFalse(viewModel.state.value.decisionsExpanded)
        viewModel.onEvent(DetailEvent.ToggleDecisions)
        advanceUntilIdle()
        assertEquals(listOf(91L), gateway.decisionCalls)
    }

    @Test
    fun olderRemoteServer404DegradesGracefullyWithoutCrashing() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(plainDetail())
        gateway.categoryResult = { _, _, _ -> Result.failure(ApiError.Server(404, "Not Found")) }
        gateway.decisionsResult = { Result.failure(ApiError.Server(404, "Not Found")) }
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(91)
        advanceUntilIdle()

        viewModel.onEvent(DetailEvent.ToggleCategoryEditor)
        viewModel.onEvent(DetailEvent.SelectCategory("重要"))
        viewModel.onEvent(DetailEvent.SubmitCategory)
        advanceUntilIdle()
        assertEquals(UnsupportedServerFeatureText, viewModel.state.value.notice)
        assertEquals("通知", viewModel.state.value.message?.category)

        viewModel.onEvent(DetailEvent.ToggleDecisions)
        advanceUntilIdle()
        assertTrue(viewModel.state.value.decisionsExpanded)
        assertEquals(UnsupportedServerFeatureText, viewModel.state.value.decisionsError)
    }

    @Test
    fun reopeningSameMessageAfterDeleteOrExternalUpdateReloadsFreshState() = runTest(dispatcher) {
        var currentDetail = plainDetail().copy(unread = 1)
        val gateway = object : DetailGateway by FakeDetailGateway(currentDetail) {
            val loadedIds = mutableListOf<Pair<Long, Boolean>>()
            var decisionsCount = 0

            override suspend fun message(id: Long, markRead: Boolean): Result<MessageDetail> {
                loadedIds += id to markRead
                return Result.success(currentDetail)
            }

            override suspend fun batch(request: BatchRequest): Result<BatchResult> =
                Result.success(BatchResult(ok = true, count = request.ids.size))

            override suspend fun decisions(id: Long): Result<MessageDecisions> {
                decisionsCount++
                return Result.success(
                    MessageDecisions(
                        messageId = id,
                        current = DecisionCurrent(id = id, category = currentDetail.category),
                        decisions = sampleDecisions(),
                    ),
                )
            }
        }
        val viewModel = DetailViewModel(gateway)

        // 第一次打开并删除：deleted 置位后由页面层清除；随后从回收站恢复并再次打开同一 id
        viewModel.onEnter(91)
        advanceUntilIdle()
        assertTrue(viewModel.state.value.markedRead)
        viewModel.clearMarkedRead()
        assertFalse(viewModel.state.value.markedRead)

        viewModel.onEvent(DetailEvent.RequestDelete)
        viewModel.onEvent(DetailEvent.ConfirmDelete)
        advanceUntilIdle()
        assertTrue(viewModel.state.value.deleted)

        // 模拟外部已恢复并改了分类，再次进入同一 messageId：deleted 必须清零且重新发请求拉最新详情
        currentDetail = currentDetail.copy(category = "重要", displayCategory = "重要", unread = 1)
        viewModel.onEnter(91)
        assertFalse("重新进入同一邮件时旧 deleted 信号必须清除", viewModel.state.value.deleted)
        advanceUntilIdle()
        assertEquals(listOf(91L to true, 91L to true), gateway.loadedIds)
        assertEquals("重要", viewModel.state.value.message?.category)

        // 展开裁决轨迹后再提交改分类：展开中的裁决轨迹必须自动重拉刷新
        viewModel.onEvent(DetailEvent.ToggleDecisions)
        advanceUntilIdle()
        assertEquals(1, gateway.decisionsCount)

        viewModel.onEvent(DetailEvent.ToggleCategoryEditor)
        viewModel.onEvent(DetailEvent.SelectCategory("订阅"))
        viewModel.onEvent(DetailEvent.SubmitCategory)
        advanceUntilIdle()
        assertEquals("展开状态下改分类应自动刷新裁决轨迹", 2, gateway.decisionsCount)
    }

    @Test
    fun unsubscribeRequiresASecondConfirmationAndUpdatesTheDetailState() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(unsubscribeDetail())
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(91)
        advanceUntilIdle()

        viewModel.onEvent(DetailEvent.RequestUnsubscribe)
        assertTrue(viewModel.state.value.confirmingUnsubscribe)
        assertTrue(gateway.unsubscribeCalls.isEmpty())

        viewModel.onEvent(DetailEvent.ConfirmUnsubscribe)
        advanceUntilIdle()

        assertEquals(listOf(91L to true), gateway.unsubscribeCalls)
        assertFalse(viewModel.state.value.confirmingUnsubscribe)
        assertEquals(1792468800.0, viewModel.state.value.message?.unsubscribedTs)
        assertTrue(viewModel.state.value.notice.orEmpty().contains("list.example.com"))
    }

    @Test
    fun viewModelNeverSubmitsUnsubscribeForRiskyOrSuspiciousMail() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(unsubscribeDetail().copy(category = "可疑", riskLevel = "none"))
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(91)
        advanceUntilIdle()

        viewModel.onEvent(DetailEvent.RequestUnsubscribe)
        viewModel.onEvent(DetailEvent.ConfirmUnsubscribe)
        advanceUntilIdle()

        assertTrue(gateway.unsubscribeCalls.isEmpty())
        assertFalse(viewModel.state.value.confirmingUnsubscribe)
    }

    @Test
    fun lateUnsubscribeResultIsNotWrittenOntoAnotherMessage() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(unsubscribeDetail())
        gateway.detailFor = { id -> unsubscribeDetail().copy(id = id) }
        val gate = CompletableDeferred<Unit>()
        gateway.unsubscribeGate = gate
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(91)
        advanceUntilIdle()
        viewModel.onEvent(DetailEvent.RequestUnsubscribe)
        viewModel.onEvent(DetailEvent.ConfirmUnsubscribe)
        advanceUntilIdle()
        assertEquals(listOf(91L to true), gateway.unsubscribeCalls)

        // 请求还在直连途中，用户已经切到另一封同样可退订的邮件
        viewModel.onEnter(92)
        advanceUntilIdle()
        gate.complete(Unit)
        advanceUntilIdle()

        val state = viewModel.state.value
        assertEquals(92L, state.message?.id)
        assertEquals("迟到的结果不能把 B 标成已退订", 0.0, state.message?.unsubscribedTs)
        assertFalse(state.unsubscribing)
        assertFalse(state.notice.orEmpty().contains("list.example.com"))
    }

    @Test
    fun unsubscribeConflictCodesAreReportedToTheUser() = runTest(dispatcher) {
        val gateway = FakeDetailGateway(unsubscribeDetail())
        gateway.unsubscribeResult = { _, _ -> Result.failure(ApiError.Conflict("busy", "in_progress")) }
        val viewModel = DetailViewModel(gateway)
        viewModel.onEnter(91)
        advanceUntilIdle()
        viewModel.onEvent(DetailEvent.RequestUnsubscribe)
        viewModel.onEvent(DetailEvent.ConfirmUnsubscribe)
        advanceUntilIdle()

        assertEquals("这封邮件的退订请求正在处理中，请勿重复提交。", viewModel.state.value.notice)
        assertFalse(viewModel.state.value.unsubscribing)
        assertEquals(0.0, viewModel.state.value.message?.unsubscribedTs)
    }
}
