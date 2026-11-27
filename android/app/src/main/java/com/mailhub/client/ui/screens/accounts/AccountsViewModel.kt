package com.mailhub.client.ui.screens.accounts

import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.mailhub.client.data.accounts.AccountBody
import com.mailhub.client.ui.screens.common.accountLabel
import com.mailhub.client.ui.screens.common.apiErrorText
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

/**
 * 账户列表状态机：加载、展开操作行、同步 / 测试 / 内联编辑（不回显旧密钥，保存后自动探测连接） / 删除。
 * 删除必须先经过确认面板，确认之后才发 DELETE（列表里不会有别的删除入口）。
 */
class AccountsViewModel(
    private val gateway: AccountsGateway,
) : ViewModel() {

    private val _state = MutableStateFlow(AccountsUiState())
    val state: StateFlow<AccountsUiState> = _state.asStateFlow()

    /** 页面每次进入调用一次：重新拉列表。 */
    fun onEnter() {
        load(showLoading = _state.value.accounts.isEmpty())
    }

    /** 添加账户成功后由宿主调用：悄悄刷新列表，不清空已有内容。 */
    fun refresh() {
        load(showLoading = false)
    }

    fun onEvent(event: AccountsEvent) {
        when (event) {
            AccountsEvent.Refresh -> load(showLoading = _state.value.accounts.isEmpty())
            is AccountsEvent.Toggle -> _state.update { current ->
                val nextExpanded = if (current.expandedId == event.accountId) 0 else event.accountId
                current.copy(
                    expandedId = nextExpanded,
                    editingId = if (nextExpanded == current.editingId) current.editingId else 0,
                    editSecret = if (nextExpanded == current.editingId) current.editSecret else "",
                    editError = null,
                )
            }

            AccountsEvent.SyncAll -> syncAll()
            is AccountsEvent.SyncNow -> syncAccount(event.accountId)
            is AccountsEvent.TestConnection -> testConnection(event.accountId)
            is AccountsEvent.StartEdit -> startEdit(event.accountId)
            AccountsEvent.CancelEdit -> _state.update {
                it.copy(editingId = 0, editSecret = "", editError = null)
            }

            is AccountsEvent.EditNameChanged -> _state.update {
                it.copy(editName = event.value, editError = null)
            }

            is AccountsEvent.EditSecretChanged -> _state.update {
                it.copy(editSecret = event.value, editError = null)
            }

            is AccountsEvent.EditHostChanged -> _state.update {
                it.copy(editHost = event.value, editError = null)
            }

            is AccountsEvent.EditPortChanged -> _state.update {
                it.copy(editPort = event.value, editError = null)
            }

            is AccountsEvent.EditEnabledChanged -> _state.update {
                it.copy(editEnabled = event.enabled, editError = null)
            }

            AccountsEvent.SubmitEdit -> submitEdit()
            is AccountsEvent.RequestDelete -> _state.update {
                it.copy(confirmingDeleteId = event.accountId)
            }

            AccountsEvent.ConfirmDelete -> confirmDelete()
            AccountsEvent.DismissDelete -> _state.update { it.copy(confirmingDeleteId = 0) }
            AccountsEvent.DismissNotice -> _state.update { it.copy(notice = null) }
            // 「添加账户 →」由外壳压栈，账户列表自身不发请求
            AccountsEvent.OpenAdd -> Unit
        }
    }

    private fun startEdit(accountId: Int) {
        val current = _state.value
        if (current.busy) return
        if (current.editingId == accountId) {
            _state.update { it.copy(editingId = 0, editSecret = "", editError = null) }
            return
        }
        val account = current.accounts.firstOrNull { it.id == accountId } ?: return
        _state.update {
            it.copy(
                expandedId = accountId,
                editingId = accountId,
                editName = account.name,
                // 绝不回显旧授权码或密码
                editSecret = "",
                editHost = account.imapHost,
                editPort = account.imapPort.takeIf { p -> p > 0 }?.toString() ?: "993",
                editEnabled = account.enabled,
                editError = null,
            )
        }
    }

    private fun submitEdit() {
        val current = _state.value
        if (current.busy) return
        val account = current.accounts.firstOrNull { it.id == current.editingId } ?: return
        val isCustom = account.provider.equals(CustomProviderKey, ignoreCase = true)
        val trimmedHost = if (isCustom) current.editHost.trim() else account.imapHost
        if (isCustom && trimmedHost.isEmpty()) {
            _state.update { it.copy(editError = "请填写 IMAP 服务器地址") }
            return
        }
        val port = if (isCustom) {
            current.editPort.trim().toIntOrNull()
        } else {
            account.imapPort.takeIf { it > 0 } ?: 993
        }
        if (port == null || port !in 1..65535) {
            _state.update { it.copy(editError = "请填写 1-65535 之间的端口") }
            return
        }
        val body = AccountBody(
            name = current.editName.trim().ifEmpty { account.email },
            provider = account.provider.ifBlank { "auto" },
            email = account.email,
            secret = current.editSecret.trim(),
            imapHost = trimmedHost,
            imapPort = port,
            pollInterval = account.pollInterval.takeIf { it >= 60 } ?: 300,
            color = account.color.ifBlank { "#38bdf8" },
            enabled = current.editEnabled,
        )
        _state.update { it.copy(busy = true, editError = null, notice = null) }
        viewModelScope.launch {
            gateway.update(account.id, body).fold(
                onSuccess = {
                    val probeNote = gateway.test(account.id).fold(
                        onSuccess = { result -> testResultText(result) },
                        onFailure = { err -> apiErrorText(err) },
                    )
                    val label = accountLabel(_state.value.accounts, account.id)
                    val prefix = if (label.isEmpty()) "已保存" else "已保存 $label"
                    _state.update {
                        it.copy(
                            busy = false,
                            editingId = 0,
                            editSecret = "",
                            editError = null,
                            notice = "$prefix · $probeNote",
                        )
                    }
                    load(showLoading = false)
                },
                onFailure = { error ->
                    _state.update {
                        it.copy(busy = false, editError = apiErrorText(error))
                    }
                },
            )
        }
    }

    private fun load(showLoading: Boolean) {
        if (showLoading) {
            _state.update { it.copy(loading = true, error = null) }
        }
        viewModelScope.launch {
            gateway.accounts().fold(
                onSuccess = { accounts ->
                    _state.update { current ->
                        val validExpanded = current.expandedId.takeIf { id -> accounts.any { it.id == id } } ?: 0
                        val validEditing = current.editingId.takeIf { id -> accounts.any { it.id == id } } ?: 0
                        current.copy(
                            accounts = accounts,
                            loading = false,
                            error = null,
                            expandedId = validExpanded,
                            editingId = validEditing,
                        )
                    }
                },
                onFailure = { error ->
                    _state.update {
                        it.copy(loading = false, error = apiErrorText(error))
                    }
                },
            )
        }
    }

    private fun syncAll() {
        if (_state.value.busy) return
        _state.update { it.copy(busy = true) }
        viewModelScope.launch {
            gateway.syncAll().fold(
                onSuccess = {
                    _state.update { it.copy(busy = false, notice = "已开始同步全部账户") }
                    load(showLoading = false)
                },
                onFailure = { error ->
                    _state.update { it.copy(busy = false, notice = apiErrorText(error)) }
                },
            )
        }
    }

    private fun syncAccount(accountId: Int) {
        if (_state.value.busy) return
        _state.update { it.copy(busy = true) }
        viewModelScope.launch {
            gateway.sync(accountId).fold(
                onSuccess = {
                    _state.update { it.copy(busy = false, notice = "已开始同步") }
                    load(showLoading = false)
                },
                onFailure = { error ->
                    _state.update { it.copy(busy = false, notice = apiErrorText(error)) }
                },
            )
        }
    }

    private fun testConnection(accountId: Int) {
        if (_state.value.busy) return
        _state.update { it.copy(busy = true) }
        viewModelScope.launch {
            gateway.test(accountId).fold(
                onSuccess = { result ->
                    _state.update { it.copy(busy = false, notice = testResultText(result)) }
                },
                onFailure = { error ->
                    _state.update { it.copy(busy = false, notice = apiErrorText(error)) }
                },
            )
        }
    }

    /** 只有确认面板里的确认按钮会走到这里。 */
    private fun confirmDelete() {
        val accountId = _state.value.confirmingDeleteId
        if (accountId == 0 || _state.value.busy) return
        val label = accountLabel(_state.value.accounts, accountId)
        _state.update { it.copy(busy = true) }
        viewModelScope.launch {
            gateway.delete(accountId).fold(
                onSuccess = {
                    _state.update { current ->
                        current.copy(
                            busy = false,
                            confirmingDeleteId = 0,
                            expandedId = 0,
                            editingId = 0,
                            editSecret = "",
                            accounts = current.accounts.filterNot { it.id == accountId },
                            notice = if (label.isEmpty()) "已删除账户" else "已删除 $label",
                        )
                    }
                },
                onFailure = { error ->
                    _state.update {
                        it.copy(busy = false, confirmingDeleteId = 0, notice = apiErrorText(error))
                    }
                },
            )
        }
    }
}

/** 手工工厂：宿主用页面自己的 Repository 组装网关。 */
class AccountsViewModelFactory(
    private val gateway: AccountsGateway,
) : ViewModelProvider.Factory {

    override fun <T : ViewModel> create(modelClass: Class<T>): T {
        @Suppress("UNCHECKED_CAST")
        return AccountsViewModel(gateway) as T
    }
}
