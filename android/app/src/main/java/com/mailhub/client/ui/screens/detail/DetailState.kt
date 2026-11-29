package com.mailhub.client.ui.screens.detail

import com.mailhub.client.data.model.Account
import com.mailhub.client.data.model.DecisionRecord
import com.mailhub.client.data.model.DefaultEditableCategories
import com.mailhub.client.data.model.MessageDetail
import com.mailhub.client.data.net.ApiError
import com.mailhub.client.ui.screens.common.accountLabel
import com.mailhub.client.ui.screens.common.apiErrorText
import com.mailhub.client.ui.screens.common.categoryLabel
import com.mailhub.client.ui.screens.common.displayCategoryNumber
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonPrimitive
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import kotlin.math.roundToInt
import java.util.Locale

/** 缺值占位符。 */
const val DetailEmptyValue: String = "—"

/** 连接旧版远端服务器且缺少新路由（HTTP 404 Not Found）时的降级说明。 */
const val UnsupportedServerFeatureText: String = "当前服务器版本不支持此功能，请升级服务端"

/** 详情页单封改分类成功后写回收件箱列表的一次性载荷。 */
data class CategorySyncUpdate(
    val id: Long,
    val category: String,
    val billTier: String,
    val displayCategory: String,
    val riskLevel: String,
)

/**
 * 详情页界面状态。[deleted] / [markedRead] / [markedUnread] / [categoryUpdated] 是给外壳看的一次性信号：
 * 外壳据此把收件箱那一行同步掉，删除时再把页面弹回去。
 */
data class DetailUiState(
    val messageId: Long = 0,
    val loading: Boolean = true,
    val error: String? = null,
    val message: MessageDetail? = null,
    val accounts: List<Account> = emptyList(),
    val categories: List<String> = emptyList(),
    /** 可供人工选择的基础分类（顺序取自 `/api/meta` 的 `categories`）。 */
    val editableCategories: List<String> = DefaultEditableCategories,
    /** 是否展开内联「修改分类」面板。 */
    val editingCategory: Boolean = false,
    /** 当前在面板中选中的目标分类。 */
    val selectedCategory: String = "",
    /** 风险邮件改到非「可疑」分类时，是否同时清除风险标记。 */
    val clearRisk: Boolean = false,
    val updatingCategory: Boolean = false,
    /** 是否展开「裁决溯源」区块（首次展开时按需请求）。 */
    val decisionsExpanded: Boolean = false,
    val decisionsLoading: Boolean = false,
    val decisionsLoaded: Boolean = false,
    val decisionsError: String? = null,
    val decisions: List<DecisionRecord> = emptyList(),
    /** 第一次删除确认（普通邮件）。 */
    val confirmingDelete: Boolean = false,
    /** 受保护邮件的二次确认。 */
    val confirmingProtected: Boolean = false,
    /** 单击退订的最终确认面板。 */
    val confirmingUnsubscribe: Boolean = false,
    val unsubscribing: Boolean = false,
    /** 待用户确认在浏览器中打开的链接。 */
    val pendingLink: String? = null,
    /** 用户确认后真正要在外部浏览器打开的链接，由页面层打开并清空。 */
    val linkToOpen: String? = null,
    val deleting: Boolean = false,
    /** 用户为本封邮件放开了外部图片（只对本次打开有效）。 */
    val showExternalImages: Boolean = false,
    val markedRead: Boolean = false,
    val markedUnread: Boolean = false,
    val deleted: Boolean = false,
    val categoryUpdated: CategorySyncUpdate? = null,
    val notice: String? = null,
)

sealed interface DetailEvent {

    data object Reload : DetailEvent

    data object MarkUnread : DetailEvent

    data object ToggleCategoryEditor : DetailEvent

    data object CancelCategoryEditor : DetailEvent

    data class SelectCategory(val category: String) : DetailEvent

    data class SetClearRisk(val clearRisk: Boolean) : DetailEvent

    data object SubmitCategory : DetailEvent

    data object ToggleDecisions : DetailEvent

    data object ReloadDecisions : DetailEvent

    data object RequestDelete : DetailEvent

    data object ConfirmDelete : DetailEvent

    data object DismissDelete : DetailEvent

    /** 受保护邮件：用户看完说明后确认删除，重发时带 override_protection。 */
    data object ConfirmProtectedDelete : DetailEvent

    data object DismissProtected : DetailEvent

    data object RequestUnsubscribe : DetailEvent

    data object ConfirmUnsubscribe : DetailEvent

    data object DismissUnsubscribe : DetailEvent

    /** 放开本封邮件的外部图片（网络加载从这一下开始才允许）。 */
    data object ShowExternalImages : DetailEvent

    /** 正文里的链接被点击。 */
    data class TapLink(val url: String) : DetailEvent

    data object ConfirmOpenLink : DetailEvent

    data object DismissOpenLink : DetailEvent

    data object DismissNotice : DetailEvent
}

/** 服务器时区；时区名不可用时退回设备时区。 */
private fun zoneOrSystem(zoneId: String): ZoneId =
    runCatching { ZoneId.of(zoneId) }.getOrElse { ZoneId.systemDefault() }

private val detailTimeFormat = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm")

/** 详情里的完整时间，按服务器时区显示到分钟。 */
fun detailTimeText(dateTs: Double, zoneId: String): String {
    if (dateTs <= 0.0) return DetailEmptyValue
    return Instant.ofEpochSecond(dateTs.toLong()).atZone(zoneOrSystem(zoneId)).format(detailTimeFormat)
}

/** 置信度百分比；没有置信度时显示占位符。 */
fun confidenceText(confidence: Double): String {
    if (confidence <= 0.0) return DetailEmptyValue
    return "${(confidence * 100).roundToInt()}%"
}

/**
 * 发件人一行的主行：**真实地址**。
 *
 * 显示名可以随便伪造（一封钓鱼邮件的显示名就能写成 `service@paypal.com`），
 * 所以详情页第一行永远给真实地址；显示名放到下一行的 caption 里补充说明。
 * 地址缺失时才退回显示名。
 */
fun senderAddressText(detail: MessageDetail): String {
    val addr = detail.senderAddr.trim()
    if (addr.isNotEmpty()) return addr
    return detail.senderName.trim().ifEmpty { DetailEmptyValue }
}

/**
 * 发件人一行的第二行：「显示名：…」。显示名为空、或与真实地址相同（忽略大小写）时
 * 不显示这一行，返回 null。
 */
fun senderNameLine(detail: MessageDetail): String? {
    val name = detail.senderName.trim()
    val addr = detail.senderAddr.trim()
    if (name.isEmpty()) return null
    if (name.equals(addr, ignoreCase = true)) return null
    return "显示名：$name"
}

/** 账户：「A1 工作邮箱」；账户列表还没到或对不上时退回服务端给的账户名。 */
fun accountText(detail: MessageDetail, accounts: List<Account>): String {
    val label = accountLabel(accounts, detail.accountId)
    val name = detail.accountName.ifBlank {
        accounts.firstOrNull { it.id == detail.accountId }?.name.orEmpty()
    }
    return when {
        label.isEmpty() -> name.ifEmpty { DetailEmptyValue }
        name.isEmpty() -> label
        else -> "$label $name"
    }
}

/** 分类：「编号 + 名称」，编号取自 /api/meta 的下发顺序。 */
fun detailCategoryText(detail: MessageDetail, categories: List<String>): String {
    val name = detail.displayCategory.ifBlank { detail.category }
    if (name.isBlank()) return DetailEmptyValue
    return categoryLabel(displayCategoryNumber(categories, name), name)
}

/** 判定依据：优先 AI 给出的原因，没有再用治理原因。 */
fun judgeReasonText(detail: MessageDetail): String {
    if (detail.aiReason.isNotBlank()) return detail.aiReason
    if (detail.governanceReason.isNotBlank()) return detail.governanceReason
    return DetailEmptyValue
}

/**
 * 是否显示验证码区块。
 *
 * 钓鱼邮件里的「验证码」是攻击者写进正文的，把它做成醒目的大号数字再加一个「复制」按钮，
 * 等于在引导用户配合攻击。服务端入库时已经清空了中高风险邮件的 otp_code，
 * 客户端这里再挡一层：只要是风险邮件就一律不显示，即使 [otpCode] 不为空。
 */
fun showsOtpBlock(isRisky: Boolean, otpCode: String): Boolean = !isRisky && otpCode.isNotBlank()

/**
 * 取详情的失败文案，一律用黑色正文说明。
 * 除兜底一句外都与 [apiErrorText] 相同，这里只保留不同的那一支。
 */
fun detailErrorText(error: Throwable): String = when (error) {
    is ApiError.Network,
    is ApiError.Unauthorized,
    is ApiError.Decode,
    is ApiError.TooManyRequests,
    is ApiError.Forbidden,
    is ApiError.Conflict,
    is ApiError.Server -> apiErrorText(error)

    else -> "加载失败，请重试"
}

/**
 * 分类纠偏与裁决溯源的错误文案：旧版远端服务端未实现新路由会返回 HTTP 404（`Not Found` 或空说明），
 * 这里统一降级为明确提示；若返回中文业务说明（如「邮件不存在」）则原样显示。
 */
fun detailActionErrorText(error: Throwable): String {
    if (error is ApiError.Server && error.code == 404) {
        val detail = error.detail?.trim()
        if (detail.isNullOrEmpty() || detail.equals("Not Found", ignoreCase = true)) {
            return UnsupportedServerFeatureText
        }
        return detail
    }
    return detailErrorText(error)
}

/**
 * 退订目标里的主机，只用于展示。
 *
 * 服务端（或本机 `:core`）同步时已把目标规范化为 `https://<主机><路径>`（不含端口与账号），
 * 安全校验只在那一处维护，这里不再重复一份规则；也不做 IDNA / Unicode 解码。
 */
fun unsubscribeTargetHost(target: String): String? {
    if (!target.startsWith("https://")) return null
    return target.substring(8).takeWhile { it != '/' && it != '?' && it != '#' }.ifEmpty { null }
}

/** 主机含 `xn--` 标签或任何非 ASCII 字符时提示用户核对（同形字欺骗风险最高的两类）。 */
fun needsIdnNotice(host: String): Boolean =
    host.any { it.code > 0x7F } || host.lowercase(Locale.ROOT).split('.').any { it.startsWith("xn--") }

/** 展示用的主机文字：需要时附上「国际化域名，请核对」。 */
fun unsubscribeHostText(host: String): String =
    if (needsIdnNotice(host)) "$host（国际化域名，请核对）" else host

/** 退订区是否给出一键退订入口：低风险、one_click、尚未退订且目标可展示。 */
fun canOneClickUnsubscribe(message: MessageDetail): Boolean =
    showsUnsubscribeSection(message) && message.unsubscribeKind == "one_click" &&
        message.unsubscribedTs <= 0.0 && unsubscribeTargetHost(message.unsubscribeTarget) != null

/** 已退订状态条：`✓ 已于 <时间> 提交一键退订（<主机>）`。 */
fun unsubscribeStatusText(message: MessageDetail, zoneId: String): String {
    val host = unsubscribeTargetHost(message.unsubscribeTarget)
    val time = detailTimeText(message.unsubscribedTs, zoneId)
    return "✓ 已于 $time 提交一键退订" + (host?.let { "（$it）" } ?: "")
}

/** 二次确认面板正文：真实发件人、目标主机、不可逆与隐私提示。 */
fun unsubscribeConfirmText(message: MessageDetail, host: String): String {
    val sender = message.senderAddr.ifBlank { "未知" }
    val displayName = message.senderName.takeIf { it.isNotBlank() && it != message.senderAddr }
        ?.let { "（显示名：$it）" } ?: ""
    return "真实发件人：$sender$displayName\n" +
        "退订目标：${unsubscribeHostText(host)}\n" +
        "不可逆：确认后会直接向该主机发送 RFC 8058 一键退订请求，无法撤销。\n" +
        "隐私：对方服务器会看到发出请求的公网 IP（本机模式为本设备，连接服务器模式为 MailHub 服务器），" +
        "并能确认该邮箱收到过这封邮件；请求不包含邮件正文。"
}

/** 自动退订区仅对低风险邮件出现；存量邮件只提供旧版数据提示。 */
fun showsUnsubscribeSection(message: MessageDetail): Boolean =
    !message.isRisky && message.category != "可疑" &&
        (message.unsubscribeKind in setOf("one_click", "https_link", "mailto") ||
            (message.unsubscribe == 1 && message.unsubscribeKind.isBlank()))

fun unsubscribeActionErrorText(error: Throwable): String = when (error) {
    is ApiError.Conflict -> when (error.code) {
        "in_progress" -> "这封邮件的退订请求正在处理中，请勿重复提交。"
        "confirm_required" -> "请先确认这次不可逆的退订操作。"
        else -> error.detail ?: "退订请求冲突，请稍后重试。"
    }
    is ApiError.TooManyRequests -> "退订操作过于频繁，请 ${error.retryAfterSec.coerceAtLeast(1)} 秒后再试。"
    is ApiError.Server -> when (error.code) {
        502 -> "退订服务器暂时失败。请稍后重试，或点「在外部浏览器打开」自行退订。"
        504 -> "安全直连退订超时；如果当前网络必须经代理，请点「在外部浏览器打开」自行退订。"
        404 -> detailActionErrorText(error)
        else -> error.detail ?: "退订失败，请稍后重试。"
    }
    else -> detailActionErrorText(error)
}

/** 按分类推导主责部展示名（与后端 `_ministry_for_category` 一致）。 */
fun ministryForCategoryText(category: String): String = when (category) {
    "可疑" -> "刑部"
    "安全" -> "兵部"
    "账单" -> "户部"
    "验证码" -> "工部"
    "订阅", "通知" -> "礼部"
    else -> "吏部"
}

/** 裁决来源的中文标签。 */
fun decisionSourceLabel(source: String): String = when (source.trim().lowercase()) {
    "rule" -> "规则"
    "ai" -> "AI"
    "user" -> "人工"
    else -> source.ifBlank { DetailEmptyValue }
}

/** 单条裁决记录的概览行：时间、主责部、来源与置信度（回退时标注）。 */
fun decisionSummaryLine(record: DecisionRecord, zoneId: String): String {
    val parts = ArrayList<String>(4)
    parts += detailTimeText(record.ts, zoneId)
    if (record.ministry.isNotBlank()) parts += record.ministry
    val conf = confidenceText(record.confidence)
    val src = decisionSourceLabel(record.source)
    parts += if (conf == DetailEmptyValue) src else "$src $conf"
    if (record.isFallback) parts += "自动回退"
    return parts.joinToString(" · ")
}

/** 单条裁决记录的分类流转文字。 */
fun decisionTransitionText(record: DecisionRecord): String {
    val before = record.categoryBefore.ifBlank { DetailEmptyValue }
    val after = record.categoryAfter.ifBlank { DetailEmptyValue }
    return "$before → $after"
}

/** 把持久化的六部布尔/枚举证据整理成简洁中文标签串；无有效信号时返回空串。 */
fun decisionEvidenceSummary(evidence: JsonObject): String {
    if (evidence.isEmpty()) return ""
    val tags = ArrayList<String>(8)
    when (evidence.str("sender_kind")) {
        "automated" -> tags += "自动发信"
        "person_or_unknown" -> tags += "人工/未知发件"
    }
    if (evidence.bool("important_relationship")) tags += "重要往来"
    if (evidence.bool("financial")) tags += "财务信号"
    if (evidence.bool("subscription")) tags += "订阅信号"
    if (evidence.bool("security")) tags += "安全信号"
    if (evidence.bool("otp")) tags += "含验证码"
    if (evidence.bool("attachment")) tags += "含附件"
    if (evidence.bool("unsubscribe")) tags += "含退订头"
    if (evidence.bool("bulk")) tags += "群发头"
    if (evidence.bool("prompt_injection")) tags += "提示词注入特征"
    val risk = evidence.str("risk_level")
    if (risk.isNotEmpty() && risk != "none") tags += "风险:$risk"
    val baseline = evidence.str("rule_category")
    if (baseline.isNotEmpty()) tags += "基线:$baseline"
    if (evidence.bool("ai_consulted")) tags += "经AI复核"
    val billTier = evidence.str("bill_tier")
    if (billTier.isNotEmpty()) tags += "定级:${billTier}账单"
    return tags.joinToString(" · ")
}

private fun JsonObject.str(key: String): String =
    this[key]?.jsonPrimitive?.contentOrNull?.trim().orEmpty()

private fun JsonObject.bool(key: String): Boolean =
    this[key]?.jsonPrimitive?.booleanOrNull == true
