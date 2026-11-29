package com.mailhub.client.data.repo

import com.mailhub.client.data.model.Account
import com.mailhub.client.data.model.BatchCategoryRequest
import com.mailhub.client.data.model.BatchCategoryResult
import com.mailhub.client.data.model.BatchRequest
import com.mailhub.client.data.model.BatchResult
import com.mailhub.client.data.model.CategoryUpdateRequest
import com.mailhub.client.data.model.CategoryUpdateResult
import com.mailhub.client.data.model.GovernanceRunRequest
import com.mailhub.client.data.model.GovernanceStatus
import com.mailhub.client.data.model.MessageDecisions
import com.mailhub.client.data.model.MessageDetail
import com.mailhub.client.data.model.MessagePage
import com.mailhub.client.data.model.Meta
import com.mailhub.client.data.model.OkResponse
import com.mailhub.client.data.model.OtpItem
import com.mailhub.client.data.model.Overview
import com.mailhub.client.data.model.UnsubscribeRequest
import com.mailhub.client.data.model.UnsubscribeResult
import com.mailhub.client.data.net.ApiError
import com.mailhub.client.data.net.MailHubApi
import com.mailhub.client.data.session.SessionManager

/** 各接口的薄封装，失败时 Result 里是 [ApiError]。客户端始终取自当前会话状态。 */
class MailRepository(private val sessionManager: SessionManager) {

    suspend fun meta(): Result<Meta> = call { it.meta() }

    suspend fun overview(): Result<Overview> = call { it.overview() }

    suspend fun governanceStatus(): Result<GovernanceStatus> = call { it.governanceStatus() }

    suspend fun runGovernance(days: Int = 0): Result<GovernanceStatus> =
        call { it.governanceRun(GovernanceRunRequest(days)) }

    suspend fun accounts(): Result<List<Account>> = call { it.accounts() }

    suspend fun syncAll(): Result<OkResponse> = call { it.syncAll() }

    suspend fun messages(
        category: String? = null,
        account: Int? = null,
        unread: Int? = null,
        query: String? = null,
        billTier: String? = null,
        pageSize: Int? = null,
        cursor: String? = null,
    ): Result<MessagePage> = call {
        it.messages(
            category = category,
            account = account,
            unread = unread,
            q = query,
            billTier = billTier,
            pageSize = pageSize,
            cursor = cursor,
        )
    }

    suspend fun message(id: Long, markRead: Boolean = false): Result<MessageDetail> =
        call { it.message(id, markRead) }

    suspend fun updateMessageCategory(
        id: Long,
        category: String,
        clearRisk: Boolean = false,
    ): Result<CategoryUpdateResult> = call {
        it.updateMessageCategory(id, CategoryUpdateRequest(category = category, clearRisk = clearRisk))
    }

    suspend fun unsubscribe(id: Long, confirmed: Boolean): Result<UnsubscribeResult> = call {
        it.unsubscribe(id, UnsubscribeRequest(confirmed = confirmed))
    }

    suspend fun messageDecisions(id: Long, limit: Int = 20): Result<MessageDecisions> =
        call { it.messageDecisions(id, limit) }

    suspend fun batch(request: BatchRequest): Result<BatchResult> = call { it.batch(request) }

    suspend fun batchCategory(request: BatchCategoryRequest): Result<BatchCategoryResult> =
        call { it.batchCategory(request) }

    suspend fun otp(limit: Int? = null): Result<List<OtpItem>> = call { it.otp(limit) }

    private suspend fun <T> call(block: suspend (MailHubApi) -> T): Result<T> {
        val client = sessionManager.currentClient()
        return client?.call(block) ?: Result.failure(ApiError.Network("尚未登录"))
    }
}
