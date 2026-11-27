package com.mailhub.client.ui.screens.accounts

import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import com.mailhub.client.data.model.Account
import com.mailhub.client.ui.screens.common.accountLabel
import com.mailhub.client.ui.swiss.ConfirmPanel
import com.mailhub.client.ui.swiss.EmptyState
import com.mailhub.client.ui.swiss.ErrorState
import com.mailhub.client.ui.swiss.GridRow
import com.mailhub.client.ui.swiss.HairlineRule
import com.mailhub.client.ui.swiss.IndexLabel
import com.mailhub.client.ui.swiss.LoadingRule
import com.mailhub.client.ui.swiss.LocalSwissColors
import com.mailhub.client.ui.swiss.SText
import com.mailhub.client.ui.swiss.SwissButton
import com.mailhub.client.ui.swiss.SwissButtonKind
import com.mailhub.client.ui.swiss.SwissSnackbar
import com.mailhub.client.ui.swiss.SwissSpace
import com.mailhub.client.ui.swiss.SwissTextButton
import com.mailhub.client.ui.swiss.SwissTextField
import com.mailhub.client.ui.swiss.SwissToggle
import com.mailhub.client.ui.swiss.SwissType
import com.mailhub.client.ui.swiss.baselineTopPadding
import com.mailhub.client.ui.swiss.cols

/**
 * 账户列表主体（无状态，不含页头与外壳）：
 *
 * - 顶部一行两个动作：「全部同步」（描边）与「添加账户」（黑色主按钮，本页唯一的主操作）；
 * - 每个账户一行：编号 A1 在第 1–2 栏，名称与邮箱在第 3–9 栏（邮箱用 caption），
 *   同步状态在第 10–12 栏（同步中 / 空闲 · HH:mm / 出错）；出错时下面再补一行错误说明；
 * - 点一行展开两行文字动作：「同步 →」「测试连接 →」与「编辑 →」「删除 →」；
 * - 点「编辑 →」内联展开名称、自定义主机/端口、新凭据（不回显旧密钥）与启用开关，保存后自动探测连接；
 * - 删除先弹确认面板，确认之后才发请求。
 */
@Composable
fun AccountsBody(
    state: AccountsUiState,
    zoneId: String,
    onEvent: (AccountsEvent) -> Unit,
    modifier: Modifier = Modifier,
    header: @Composable () -> Unit = {},
) {
    val colors = LocalSwissColors.current
    Box(modifier = modifier.fillMaxSize()) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .verticalScroll(rememberScrollState()),
        ) {
            header()
            val notice = state.notice
            if (notice != null) {
                DismissibleSnackbar(
                    message = notice,
                    onDismiss = { onEvent(AccountsEvent.DismissNotice) },
                )
                Spacer(modifier = Modifier.height(SwissSpace.S))
            }
            GridRow {
                SwissButton(
                    text = "全部同步",
                    onClick = { onEvent(AccountsEvent.SyncAll) },
                    kind = SwissButtonKind.Outline,
                    enabled = !state.busy,
                    modifier = Modifier.cols(1, 6),
                )
                SwissButton(
                    text = "添加账户",
                    onClick = { onEvent(AccountsEvent.OpenAdd) },
                    kind = SwissButtonKind.Primary,
                    modifier = Modifier.cols(7, 6),
                )
            }
            Spacer(modifier = Modifier.height(SwissSpace.M))
            when {
                state.error != null && state.accounts.isEmpty() -> {
                    ErrorState(
                        message = state.error,
                        onRetry = { onEvent(AccountsEvent.Refresh) },
                    )
                }

                state.loading && state.accounts.isEmpty() -> {
                    Spacer(modifier = Modifier.height(SwissSpace.S))
                    LoadingRule()
                }

                state.accounts.isEmpty() -> {
                    Spacer(modifier = Modifier.height(SwissSpace.S))
                    EmptyState(
                        index = "05",
                        title = "没有账户",
                        body = "用上面的「添加账户」接入第一个邮箱。",
                    )
                }

                else -> {
                    state.accounts.forEach { account ->
                        AccountRow(
                            account = account,
                            label = accountLabel(state.accounts, account.id),
                            zoneId = zoneId,
                            expanded = state.expandedId == account.id,
                            editing = state.editingId == account.id,
                            state = state,
                            onEvent = onEvent,
                        )
                    }
                    Spacer(modifier = Modifier.height(SwissSpace.S))
                    HairlineRule(color = colors.foreground)
                }
            }
            Spacer(modifier = Modifier.height(SwissSpace.Xxl))
        }
        val confirmingId = state.confirmingDeleteId
        if (confirmingId != 0) {
            val label = accountLabel(state.accounts, confirmingId)
            ConfirmPanel(
                title = deleteTitle(label),
                message = DeleteMessage,
                confirmText = "删除",
                onConfirm = { onEvent(AccountsEvent.ConfirmDelete) },
                onCancel = { onEvent(AccountsEvent.DismissDelete) },
                danger = true,
            )
        }
    }
}

/**
 * 一个账户：上线细线、编号、名称、邮箱、同步状态；展开后显示同步 / 测试连接 / 编辑 / 删除四个动作。
 */
@Composable
private fun AccountRow(
    account: Account,
    label: String,
    zoneId: String,
    expanded: Boolean,
    editing: Boolean,
    state: AccountsUiState,
    onEvent: (AccountsEvent) -> Unit,
) {
    val colors = LocalSwissColors.current
    val interactionSource = remember { MutableInteractionSource() }
    val name = account.name.ifBlank { account.email }
    val status = syncStatusText(account, zoneId)
    val failure = syncErrorText(account)
    val busy = state.busy
    Column(modifier = Modifier.fillMaxWidth()) {
        HairlineRule(color = colors.foreground)
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .clickable(
                    interactionSource = interactionSource,
                    indication = null,
                    role = Role.Button,
                    onClick = { onEvent(AccountsEvent.Toggle(account.id)) },
                ),
        ) {
            Spacer(modifier = Modifier.height(SwissSpace.Xs))
            GridRow {
                IndexLabel(index = label, modifier = Modifier.cols(1, 2))
                SText(
                    text = name,
                    style = SwissType.body().copy(fontWeight = FontWeight.Bold),
                    modifier = Modifier.cols(3, 7),
                    color = colors.foreground,
                    maxLines = 1,
                )
                SText(
                    text = status,
                    style = SwissType.caption(),
                    modifier = Modifier
                        .cols(10, 3)
                        .padding(
                            top = baselineTopPadding(
                                fromStyle = SwissType.caption(),
                                fromText = status,
                                toStyle = SwissType.body(),
                                toText = name,
                            ),
                        ),
                    color = colors.foreground,
                    maxLines = 1,
                )
            }
            Spacer(modifier = Modifier.height(SwissSpace.Xxs))
            GridRow {
                SText(
                    text = account.email,
                    style = SwissType.caption(),
                    modifier = Modifier.cols(3, 7),
                    color = colors.foreground,
                    maxLines = 1,
                )
            }
            if (failure.isNotEmpty()) {
                Spacer(modifier = Modifier.height(SwissSpace.Xxs))
                GridRow {
                    SText(
                        text = failure,
                        style = SwissType.caption(),
                        modifier = Modifier.cols(3, 10),
                        color = colors.foreground,
                    )
                }
            }
            Spacer(modifier = Modifier.height(SwissSpace.Xs))
        }
        if (expanded) {
            GridRow {
                SwissTextButton(
                    text = "同步 →",
                    onClick = { onEvent(AccountsEvent.SyncNow(account.id)) },
                    enabled = !busy,
                    modifier = Modifier.cols(3, 5),
                )
                SwissTextButton(
                    text = "测试连接 →",
                    onClick = { onEvent(AccountsEvent.TestConnection(account.id)) },
                    enabled = !busy,
                    modifier = Modifier.cols(8, 5),
                )
            }
            GridRow {
                SwissTextButton(
                    text = if (editing) "收起编辑 ↑" else "编辑 →",
                    onClick = { onEvent(AccountsEvent.StartEdit(account.id)) },
                    enabled = !busy,
                    modifier = Modifier.cols(3, 5),
                )
                SwissTextButton(
                    text = "删除 →",
                    onClick = { onEvent(AccountsEvent.RequestDelete(account.id)) },
                    enabled = !busy,
                    modifier = Modifier.cols(8, 5),
                )
            }
            if (editing) {
                AccountEditSection(account = account, state = state, onEvent = onEvent)
            }
            Spacer(modifier = Modifier.height(SwissSpace.Xs))
        }
    }
}

/** 账户内联编辑面板：更新显示名称、自定义主机/端口、授权码/密码（不回显旧密钥）与自动同步开关。 */
@Composable
private fun AccountEditSection(
    account: Account,
    state: AccountsUiState,
    onEvent: (AccountsEvent) -> Unit,
) {
    val colors = LocalSwissColors.current
    val isCustom = account.provider.equals(CustomProviderKey, ignoreCase = true)
    val isOAuth = account.authType.equals("oauth", ignoreCase = true)
    Spacer(modifier = Modifier.height(SwissSpace.Xs))
    HairlineRule(color = colors.foreground)
    Spacer(modifier = Modifier.height(SwissSpace.S))
    GridRow {
        SwissTextField(
            value = state.editName,
            onValueChange = { onEvent(AccountsEvent.EditNameChanged(it)) },
            label = "显示名称",
            placeholder = account.email,
            enabled = !state.busy,
            keyboardOptions = KeyboardOptions(imeAction = ImeAction.Next),
            modifier = Modifier.cols(3, 10),
        )
    }
    if (isCustom) {
        Spacer(modifier = Modifier.height(SwissSpace.S))
        GridRow {
            SwissTextField(
                value = state.editHost,
                onValueChange = { onEvent(AccountsEvent.EditHostChanged(it)) },
                label = "IMAP 服务器地址",
                placeholder = "imap.example.com",
                enabled = !state.busy,
                keyboardOptions = KeyboardOptions(
                    keyboardType = KeyboardType.Uri,
                    imeAction = ImeAction.Next,
                ),
                modifier = Modifier.cols(3, 6),
            )
            SwissTextField(
                value = state.editPort,
                onValueChange = { onEvent(AccountsEvent.EditPortChanged(it)) },
                label = "端口",
                placeholder = "993",
                enabled = !state.busy,
                keyboardOptions = KeyboardOptions(
                    keyboardType = KeyboardType.Number,
                    imeAction = ImeAction.Next,
                ),
                modifier = Modifier.cols(9, 4),
            )
        }
    }
    if (!isOAuth) {
        Spacer(modifier = Modifier.height(SwissSpace.S))
        GridRow {
            SwissTextField(
                value = state.editSecret,
                onValueChange = { onEvent(AccountsEvent.EditSecretChanged(it)) },
                label = "新授权码 / 密码（留空保持原凭据）",
                placeholder = "输入新凭据以更新",
                enabled = !state.busy,
                visualTransformation = PasswordVisualTransformation(),
                keyboardOptions = KeyboardOptions(
                    keyboardType = KeyboardType.Password,
                    imeAction = ImeAction.Done,
                ),
                keyboardActions = KeyboardActions(onDone = { onEvent(AccountsEvent.SubmitEdit) }),
                modifier = Modifier.cols(3, 10),
            )
        }
    } else {
        Spacer(modifier = Modifier.height(SwissSpace.Xs))
        GridRow {
            SText(
                text = "OAuth 账户如需更换令牌，请使用「添加账户」重新授权登录。",
                style = SwissType.caption(),
                modifier = Modifier.cols(3, 10),
                color = colors.foreground,
            )
        }
    }
    Spacer(modifier = Modifier.height(SwissSpace.S))
    GridRow {
        SwissToggle(
            checked = state.editEnabled,
            onCheckedChange = { if (!state.busy) onEvent(AccountsEvent.EditEnabledChanged(it)) },
            label = "启用自动同步",
            modifier = Modifier.cols(3, 10),
        )
    }
    val editError = state.editError
    if (editError != null) {
        Spacer(modifier = Modifier.height(SwissSpace.Xs))
        GridRow {
            SText(
                text = editError,
                style = SwissType.body(),
                modifier = Modifier.cols(3, 10),
                color = colors.foreground,
            )
        }
    }
    Spacer(modifier = Modifier.height(SwissSpace.S))
    GridRow {
        SwissButton(
            text = if (state.busy) "检测中" else "保存并测试",
            onClick = { onEvent(AccountsEvent.SubmitEdit) },
            kind = SwissButtonKind.Primary,
            enabled = !state.busy,
            modifier = Modifier.cols(3, 5),
        )
        SwissButton(
            text = "取消",
            onClick = { onEvent(AccountsEvent.CancelEdit) },
            kind = SwissButtonKind.Outline,
            enabled = !state.busy,
            modifier = Modifier.cols(8, 5),
        )
    }
}

/** 点一下就关掉的提示条。 */
@Composable
private fun DismissibleSnackbar(message: String, onDismiss: () -> Unit) {
    val interactionSource = remember { MutableInteractionSource() }
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(
                interactionSource = interactionSource,
                indication = null,
                role = Role.Button,
                onClick = onDismiss,
            ),
    ) {
        SwissSnackbar(message = message)
    }
}
