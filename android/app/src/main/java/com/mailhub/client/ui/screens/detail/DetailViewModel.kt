package com.mailhub.client.ui.screens.detail

import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.mailhub.client.data.model.BatchRequest
import com.mailhub.client.data.model.DefaultEditableCategories
import com.mailhub.client.data.net.ApiError
import com.mailhub.client.data.repo.MailRepository
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

/** 风险邮件点链接时的固定提示。 */
const val RiskyLinkBlockedText: String = "风险邮件已禁用链接"

/**
 * 详情页状态机：打开即标已读，处理链接确认与两步删除。
 *
 * 删除先发一次 batch([id], "delete")；服务端返回 403 且带 protected 时进入二次确认，
 * 用户确认后带 override_protection 重发（只对恰好一封邮件生效，服务端会核对）。
 */
class DetailViewModel(private val gateway: DetailGateway) : ViewModel() {

    private val _state = MutableStateFlow(DetailUiState())
    val state: StateFlow<DetailUiState> = _state.asStateFlow()

    private var loadedId = 0L

    /**
     * 每次从外壳路由进入详情页时调用。
     *
     * 同一会话内用户可能删除后从回收站恢复同一封邮件、在收件箱批量改分类或在安全中心撤销操作，
     * 因此重新进入同一 messageId 也必须重置瞬态信号并拉取最新详情（保留已加载的账户与分类字典避免闪烁）。
     */
    fun onEnter(messageId: Long) {
        loadedId = messageId
        val previous = _state.value
        _state.value = DetailUiState(
            messageId = messageId,
            accounts = previous.accounts,
            categories = previous.categories,
            editableCategories = previous.editableCategories,
        )
        loadMeta()
        loadMessage(messageId)
    }

    /** 失败后重试：清掉旧内容重新拉一次。 */
    fun reload() {
        val id = loadedId
        if (id <= 0L) return
        _state.update { it.copy(loading = true, error = null) }
        loadMessage(id)
    }

    private fun loadMeta() {
        viewModelScope.launch {
            gateway.meta().onSuccess { meta ->
                _state.update {
                    it.copy(
                        categories = meta.displayCategories,
                        editableCategories = meta.categories.ifEmpty { DefaultEditableCategories },
                    )
                }
            }
        }
        viewModelScope.launch {
            gateway.accounts().onSuccess { accounts ->
                _state.update { it.copy(accounts = accounts) }
            }
        }
    }

    private fun loadMessage(messageId: Long) {
        viewModelScope.launch {
            gateway.message(messageId, markRead = true).fold(
                onSuccess = { detail ->
                    _state.update {
                        it.copy(
                            loading = false,
                            error = null,
                            message = detail,
                            selectedCategory = it.selectedCategory.ifBlank { detail.category },
                            // 服务端在响应前就地标了已读，这里同步给收件箱那一行
                            markedRead = detail.isUnread,
                        )
                    }
                },
                onFailure = { error ->
                    _state.update { it.copy(loading = false, error = detailErrorText(error)) }
                },
            )
        }
    }

    fun onEvent(event: DetailEvent) {
        when (event) {
            DetailEvent.Reload -> reload()
            DetailEvent.MarkUnread -> markUnread()
            DetailEvent.ToggleCategoryEditor -> toggleCategoryEditor()
            DetailEvent.CancelCategoryEditor -> _state.update {
                it.copy(editingCategory = false, clearRisk = false)
            }

            is DetailEvent.SelectCategory -> _state.update {
                it.copy(
                    selectedCategory = event.category,
                    clearRisk = if (event.category == "可疑") false else it.clearRisk,
                )
            }

            is DetailEvent.SetClearRisk -> _state.update {
                it.copy(clearRisk = event.clearRisk && it.selectedCategory != "可疑")
            }

            DetailEvent.SubmitCategory -> submitCategory()
            DetailEvent.ToggleDecisions -> toggleDecisions()
            DetailEvent.ReloadDecisions -> loadDecisions(force = true)
            DetailEvent.RequestDelete -> _state.update { it.copy(confirmingDelete = true) }
            DetailEvent.DismissDelete -> _state.update { it.copy(confirmingDelete = false) }
            DetailEvent.ConfirmDelete -> delete(overrideProtection = false)
            DetailEvent.ConfirmProtectedDelete -> delete(overrideProtection = true)
            DetailEvent.DismissProtected -> _state.update { it.copy(confirmingProtected = false) }
            DetailEvent.RequestUnsubscribe -> requestUnsubscribeConfirmation()
            DetailEvent.ConfirmUnsubscribe -> unsubscribe()
            DetailEvent.DismissUnsubscribe -> _state.update { it.copy(confirmingUnsubscribe = false) }
            DetailEvent.ShowExternalImages -> _state.update {
                it.copy(showExternalImages = true, notice = null)
            }

            is DetailEvent.TapLink -> onTapLink(event.url)
            DetailEvent.ConfirmOpenLink -> _state.update {
                it.copy(linkToOpen = it.pendingLink, pendingLink = null)
            }

            DetailEvent.DismissOpenLink -> _state.update { it.copy(pendingLink = null) }
            DetailEvent.DismissNotice -> _state.update { it.copy(notice = null) }
        }
    }

    /** 页面层打开浏览器后回调，把一次性信号清掉。 */
    fun clearOpenedLink() {
        _state.update { it.copy(linkToOpen = null) }
    }

    /** 页面层把已读/未读/删除/分类变更同步给外壳后清空一次性信号。 */
    fun clearMarkedRead() {
        _state.update { it.copy(markedRead = false) }
    }

    fun clearMarkedUnread() {
        _state.update { it.copy(markedUnread = false) }
    }

    fun clearDeleted() {
        _state.update { it.copy(deleted = false) }
    }

    /** 页面层把分类变更写回收件箱后清空一次性信号。 */
    fun clearCategoryUpdated() {
        _state.update { it.copy(categoryUpdated = null) }
    }

    private fun toggleCategoryEditor() {
        _state.update { current ->
            val opening = !current.editingCategory
            val defaultCat = current.message?.category?.ifBlank { "其他" } ?: "其他"
            current.copy(
                editingCategory = opening,
                selectedCategory = if (opening) defaultCat else current.selectedCategory,
                clearRisk = false,
                notice = if (opening) null else current.notice,
            )
        }
    }

    private fun submitCategory() {
        val current = _state.value
        val message = current.message ?: return
        val target = current.selectedCategory.trim()
        if (target.isEmpty() || current.updatingCategory || current.deleting) return
        val effectiveClearRisk = current.clearRisk && target != "可疑"
        _state.update { it.copy(updatingCategory = true, notice = null) }
        viewModelScope.launch {
            gateway.updateCategory(
                id = message.id,
                category = target,
                clearRisk = effectiveClearRisk,
            ).fold(
                onSuccess = { result ->
                    val displayCat = result.displayCategory.ifBlank { result.category }
                    var reason = "用户手动修正分类：「${message.category}」→「${result.category}」"
                    if (effectiveClearRisk && (message.isRisky || message.category == "可疑")) {
                        reason += "（已确认非风险邮件）"
                    }
                    val updatedMessage = message.copy(
                        category = result.category,
                        billTier = result.billTier,
                        displayCategory = displayCat,
                        riskLevel = result.riskLevel,
                        riskReasons = if (result.riskLevel == "none") "" else message.riskReasons,
                        confidence = 1.0,
                        aiReason = "",
                        governanceMinistry = ministryForCategoryText(result.category),
                        governanceSource = "user",
                        governanceReason = reason,
                    )
                    val shouldReloadDecisions = _state.value.decisionsExpanded
                    _state.update { state ->
                        state.copy(
                            updatingCategory = false,
                            editingCategory = false,
                            clearRisk = false,
                            selectedCategory = result.category,
                            message = updatedMessage,
                            decisionsLoaded = false,
                            categoryUpdated = CategorySyncUpdate(
                                id = message.id,
                                category = result.category,
                                billTier = result.billTier,
                                displayCategory = displayCat,
                                riskLevel = result.riskLevel,
                            ),
                            notice = "已改为「$displayCat」",
                        )
                    }
                    if (shouldReloadDecisions) {
                        loadDecisions(force = true)
                    }
                },
                onFailure = { error ->
                    _state.update {
                        it.copy(
                            updatingCategory = false,
                            notice = detailActionErrorText(error),
                        )
                    }
                },
            )
        }
    }

    private fun toggleDecisions() {
        val willExpand = !_state.value.decisionsExpanded
        _state.update { it.copy(decisionsExpanded = willExpand) }
        if (willExpand && !_state.value.decisionsLoaded && !_state.value.decisionsLoading) {
            loadDecisions(force = false)
        }
    }

    private fun loadDecisions(force: Boolean) {
        val current = _state.value
        val id = current.message?.id ?: current.messageId
        if (id <= 0L || current.decisionsLoading) return
        if (!force && current.decisionsLoaded) return
        _state.update { it.copy(decisionsLoading = true, decisionsError = null) }
        viewModelScope.launch {
            gateway.decisions(id).fold(
                onSuccess = { response ->
                    _state.update {
                        it.copy(
                            decisionsLoading = false,
                            decisionsLoaded = true,
                            decisionsError = null,
                            decisions = response.decisions,
                        )
                    }
                },
                onFailure = { error ->
                    _state.update {
                        it.copy(
                            decisionsLoading = false,
                            decisionsError = detailActionErrorText(error),
                        )
                    }
                },
            )
        }
    }

    /** 链接点击：风险邮件直接提示不可用，其余弹确认框交给系统浏览器。 */
    private fun onTapLink(url: String) {
        val message = _state.value.message ?: return
        val config = mailWebViewConfig(
            isRisky = message.isRisky,
            showExternalImages = _state.value.showExternalImages,
        )
        when (linkTapFor(url, config)) {
            LinkTap.Blocked -> _state.update { current ->
                current.copy(
                    notice = if (message.isRisky) {
                        RiskyLinkBlockedText
                    } else {
                        "只允许打开 http(s) 链接"
                    },
                )
            }

            LinkTap.Confirm -> _state.update { it.copy(pendingLink = url, notice = null) }
        }
    }

    /** 标为未读：同一封邮件单发一次 batch。 */
    private fun markUnread() {
        val id = _state.value.message?.id ?: return
        if (_state.value.deleting) return
        viewModelScope.launch {
            gateway.batch(
                BatchRequest(ids = listOf(id), action = "unread", confirmed = true),
            ).fold(
                onSuccess = {
                    _state.update { current ->
                        current.copy(
                            message = current.message?.copy(unread = 1),
                            markedUnread = true,
                        )
                    }
                },
                onFailure = { error ->
                    _state.update { it.copy(notice = detailErrorText(error)) }
                },
            )
        }
    }

    /**
     * 删除这一封。第一次不带 override_protection；被安全策略拦下（403 + protected）
     * 时进入二次确认，确认后带 override_protection 重发。
     */
    private fun delete(overrideProtection: Boolean) {
        val id = _state.value.message?.id ?: return
        if (_state.value.deleting) return
        _state.update {
            it.copy(
                confirmingDelete = false,
                confirmingProtected = false,
                deleting = true,
                notice = null,
            )
        }
        viewModelScope.launch {
            gateway.batch(
                BatchRequest(
                    ids = listOf(id),
                    action = "delete",
                    confirmed = true,
                    overrideProtection = overrideProtection,
                ),
            ).fold(
                onSuccess = {
                    _state.update { current -> current.copy(deleting = false, deleted = true) }
                },
                onFailure = { error ->
                    if (error is ApiError.Forbidden && error.protected && !overrideProtection) {
                        _state.update { current ->
                            current.copy(deleting = false, confirmingProtected = true)
                        }
                    } else {
                        _state.update { current ->
                            current.copy(deleting = false, notice = detailErrorText(error))
                        }
                    }
                },
            )
        }
    }

    private fun requestUnsubscribeConfirmation() {
        val message = _state.value.message ?: return
        if (!canOneClickUnsubscribe(message)) return
        _state.update { it.copy(confirmingUnsubscribe = true, notice = null) }
    }

    private fun unsubscribe() {
        val current = _state.value
        val message = current.message ?: return
        if (!current.confirmingUnsubscribe || current.unsubscribing || !canOneClickUnsubscribe(message)) {
            _state.update { it.copy(confirmingUnsubscribe = false) }
            return
        }
        val requestId = message.id
        _state.update { it.copy(confirmingUnsubscribe = false, unsubscribing = true, notice = null) }
        viewModelScope.launch {
            val result = gateway.unsubscribe(requestId, confirmed = true)
            // 外壳复用同一个 ViewModel：直连最长约 15 秒，期间用户可能已切到别的邮件，
            // 迟到的结果只能写回发起请求的那一封，不能落到当前打开的其他邮件上
            _state.update { state ->
                val shown = state.message
                if (shown == null || shown.id != requestId) return@update state
                result.fold(
                    onSuccess = { done ->
                        state.copy(
                            unsubscribing = false,
                            message = shown.copy(unsubscribedTs = done.unsubscribedTs),
                            notice = if (done.alreadyUnsubscribed) {
                                "这封邮件已经退订。"
                            } else {
                                "已向 ${done.host} 提交退订请求。"
                            },
                        )
                    },
                    onFailure = { error ->
                        state.copy(unsubscribing = false, notice = unsubscribeActionErrorText(error))
                    },
                )
            }
        }
    }
}

/** 手工工厂：详情页只依赖邮件仓库。 */
class DetailViewModelFactory(
    private val mailRepository: MailRepository,
) : ViewModelProvider.Factory {

    override fun <T : ViewModel> create(modelClass: Class<T>): T {
        @Suppress("UNCHECKED_CAST")
        return DetailViewModel(detailGatewayOf(mailRepository)) as T
    }
}
