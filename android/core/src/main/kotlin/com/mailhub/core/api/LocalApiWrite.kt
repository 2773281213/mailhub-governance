package com.mailhub.core.api

import com.mailhub.core.billing.Billing
import com.mailhub.core.db.Row
import com.mailhub.core.db.SettingsSchema
import com.mailhub.core.db.toJsonText
import com.mailhub.core.governance.Governance
import com.mailhub.core.imap.connectionErrorText
import com.mailhub.core.imap.isAuthFailure
import com.mailhub.core.net.OneClickUnsubscribe
import com.mailhub.core.net.UnsubscribeBlockedException
import com.mailhub.core.net.UnsubscribeInvalidUrlException
import com.mailhub.core.net.UnsubscribeTimeoutException
import com.mailhub.core.net.UnsubscribeUpstreamException
import com.mailhub.core.providers.APP_PASSWORD
import com.mailhub.core.providers.detect
import com.mailhub.core.providers.get
import com.mailhub.core.rules.Policy
import com.mailhub.core.rules.Rules
import com.mailhub.core.sync.INITIAL_IMPORT_KEY_PREFIX
import com.mailhub.core.sync.SyncAccount
import com.mailhub.core.sync.resolveSecret
import com.mailhub.core.text.Py
import com.mailhub.core.text.PyRegex
import com.mailhub.core.text.cpSlice
import com.mailhub.core.text.pyStrip
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.jsonObject
import java.util.Locale
import java.util.logging.Logger

/**
 * `LocalApi` 的写接口，逐路由对照 `app.py`（函数名写在各自的 KDoc 里）。
 *
 * 与读接口一样：**服务器就是规格**，状态码、响应头、`{"detail": ...}` 文本都必须一致。
 * 本机语义不同的地方（见 `LOCAL_MODE.md` 附录 A）在文件末尾，由 `LocalApiWriteTest` 钉死。
 *
 * 线程模型：这些函数都在 OkHttp 的工作线程上**阻塞**执行。触发同步与回放服务器动作交给
 * 注入的 [SyncBackend]；[SyncBackend] 的调用一律在 `Db.transaction` 之外（同步会在另一条线程
 * 上去抢同一把数据库锁，事务里等它必然死锁）。
 */

private val log: Logger = Logger.getLogger("com.mailhub.core.api.LocalApiWrite")

/** 邮箱地址，对应 `oauth_auth._EMAIL_RE`：`^[^@\s]{1,64}@[^@\s]{1,189}$`。 */
private val EMAIL_RE = PyRegex.compile("^[^@\\s]{1,64}@[^@\\s]{1,189}$")

/** 账户颜色，对应 `oauth_auth._COLOR_RE`：`^#[0-9a-fA-F]{6}$`。 */
private val COLOR_RE = PyRegex.compile("^#[0-9a-fA-F]{6}$")

/** 添加账户时重复邮箱的提示，对应 `create_account` 里的 409。 */
private const val DUPLICATE_ACCOUNT = "这个邮箱已经添加过了，请在账户列表里编辑或重新授权"

/** 批量接口一次最多处理多少封，对应 `body.ids[:500]`。 */
private const val BATCH_MAX_IDS = 500

/** `/api/accounts` 的请求体字段，对应 `AccountBody`。 */
private val ACCOUNT_FIELDS: List<BodyField> = listOf(
    BodyField("name", BodyType.STRING, default = ""),
    BodyField("provider", BodyType.STRING, default = "auto"),
    BodyField("email", BodyType.STRING, required = true),
    BodyField("secret", BodyType.STRING, default = ""),
    BodyField("imap_host", BodyType.STRING, default = ""),
    BodyField("imap_port", BodyType.INT, default = 993L),
    BodyField("poll_interval", BodyType.INT, default = 300L),
    BodyField("color", BodyType.STRING, default = "#38bdf8"),
    BodyField("enabled", BodyType.BOOL, default = true),
)

/** `/api/messages/batch` 的请求体字段，对应 `BatchBody`。 */
private val BATCH_FIELDS: List<BodyField> = listOf(
    BodyField("ids", BodyType.INT_LIST, required = true),
    BodyField("action", BodyType.STRING, required = true),
    BodyField("server", BodyType.BOOL, default = false),
    BodyField("confirmed", BodyType.BOOL, default = false),
    BodyField("override_protection", BodyType.BOOL, default = false),
)

/** `/api/trash/restore` 的请求体字段，对应 `IdsBody`。 */
private val IDS_FIELDS: List<BodyField> = listOf(
    BodyField("ids", BodyType.INT_LIST, required = true),
)

/** `/api/messages/batch-category` 的请求体字段，对应 `BatchCategoryBody`。 */
private val BATCH_CATEGORY_FIELDS: List<BodyField> = listOf(
    BodyField("ids", BodyType.INT_LIST, required = true),
    BodyField("category", BodyType.STRING, required = true),
)

private const val BATCH_CATEGORY_SKIP_REASON =
    "中高风险或「可疑」邮件需逐封确认并勾选「清除风险标记」，批量改分类已自动跳过"

/** `/api/messages/{msg_id}/unsubscribe` 的请求体字段，对应 `UnsubscribeBody`。 */
private val UNSUBSCRIBE_FIELDS: List<BodyField> = listOf(
    BodyField("confirmed", BodyType.BOOL, default = false),
)

/** `/api/messages/{msg_id}/category` 的请求体字段，对应 `CategoryUpdateBody`。 */
private val CATEGORY_UPDATE_FIELDS: List<BodyField> = listOf(
    BodyField("category", BodyType.STRING, required = true),
    BodyField("clear_risk", BodyType.BOOL, default = false),
    BodyField("create_rule", BodyType.STRING, default = ""),
)

private val CATEGORY_CREATE_RULES: Set<String> = setOf("", "sender", "domain")

/**
 * `/api/governance/run` 的请求体字段，对应 `GovernanceRunBody`
 * （`days: int = Field(0, ge=0, le=90)`）。
 */
private val GOVERNANCE_RUN_FIELDS: List<BodyField> = listOf(
    BodyField("days", BodyType.INT, default = 0L, ge = 0L, le = 90L),
)

/**
 * `/api/settings` 的请求体字段，对应 `SettingsBody` 的全部字段（顺序与 `app.py` 相同，
 * 422 的 `detail` 顺序依赖它）。
 *
 * `SettingsBody` 的每个字段都是 `X | None = None`，所以它们**都可空**：显式传 `null` 表示
 * 「不修改这一项」，与字段缺失等价；传成别的类型才是 422。
 *
 * 凭据类字段在本机模式下一律 400（见 [putSettingsRoute] 的 KDoc），但仍然写进声明里：
 * 先按 pydantic 的规则解析类型，类型不对时回 422 而不是 400——与服务器一致。
 */
private val SETTINGS_FIELDS: List<BodyField> = listOf(
    "ai_enabled" to BodyType.BOOL,
    "ai_base_url" to BodyType.STRING,
    "ai_key" to BodyType.STRING,
    "ai_model" to BodyType.STRING,
    "ai_send_body" to BodyType.BOOL,
    "ai_scope" to BodyType.STRING,
    "ai_backfill_days" to BodyType.INT,
    "clean_otp_days" to BodyType.INT,
    "clean_server" to BodyType.BOOL,
    "clean_bill_minor_days" to BodyType.INT,
    "sync_read_state" to BodyType.BOOL,
    "imap_idle_enabled" to BodyType.BOOL,
    "bill_amount_threshold" to BodyType.FLOAT,
    "bill_routine_count" to BodyType.INT,
    "bill_auto_renew" to BodyType.STRING,
    "bill_refund" to BodyType.STRING,
    "digest_hour" to BodyType.INT,
    "old_password" to BodyType.STRING,
    "new_password" to BodyType.STRING,
    "notify_bark_url" to BodyType.STRING,
    "clear_notify_bark" to BodyType.BOOL,
    "notify_tg_token" to BodyType.STRING,
    "clear_notify_tg_token" to BodyType.BOOL,
    "notify_tg_chat" to BodyType.STRING,
    "notify_onepush_config" to BodyType.STRING,
    "clear_notify_onepush" to BodyType.BOOL,
    "notify_important" to BodyType.BOOL,
    "notify_otp" to BodyType.BOOL,
    "body_keep_days" to BodyType.INT,
    "google_oauth_client_id" to BodyType.STRING,
    "google_oauth_client_secret" to BodyType.STRING,
    "clear_google_oauth_client_secret" to BodyType.BOOL,
    "microsoft_oauth_client_id" to BodyType.STRING,
    "microsoft_oauth_client_secret" to BodyType.STRING,
    "clear_microsoft_oauth_client_secret" to BodyType.BOOL,
).map { (name, type) -> BodyField(name, type, nullable = true) }

/** 本机模式不提供的 OAuth 登录入口的统一说明（附录 A）。 */
private const val LOCAL_OAUTH_UNSUPPORTED = "本机模式暂不支持 OAuth 登录"

// ---------------- 账户 ----------------

/** 一次账户请求的可变工作副本，对应 `_normalize_account_body` 就地改写 pydantic 模型。 */
private class AccountBody(
    var name: String,
    var provider: String,
    var email: String,
    val secret: String,
    val imapHost: String,
    val imapPort: Long,
    var pollInterval: Long,
    val color: String,
    val enabled: Boolean,
)

private fun accountBody(call: Call): AccountBody {
    val body = parseBody(call.json(), ACCOUNT_FIELDS)
    return AccountBody(
        name = body.str("name"),
        provider = body.str("provider"),
        email = body.str("email"),
        secret = body.str("secret"),
        imapHost = body.str("imap_host"),
        imapPort = body.long("imap_port"),
        pollInterval = body.long("poll_interval"),
        color = body.str("color"),
        enabled = body.bool("enabled"),
    )
}

/**
 * 对应 `_normalize_account_body` + `oauth_auth.normalize_account_identity`：
 * 识别服务商、校验邮箱格式，并把 `poll_interval` 夹到 60～86400 秒。
 *
 * 服务商与邮箱域名对不上时拒绝：用户把 QQ 邮箱填成 Gmail 时，让服务商表去猜主机名必然连不上。
 */
private fun normalizeAccountBody(body: AccountBody) {
    var requested = (if (body.provider.isEmpty()) "auto" else body.provider).pyStrip()
        .lowercase(Locale.ROOT)
    val normalizedEmail = body.email.pyStrip().lowercase(Locale.ROOT)
    val detected = detect(normalizedEmail)
    if (requested == "auto") {
        requested = detected
    } else if (requested != "custom" && detected != "custom" && requested != detected) {
        val label = get(detected)?.label ?: detected
        throw ApiException(
            400,
            "邮箱域名已识别为「$label」，请使用自动识别或选择匹配的服务商",
        )
    }
    val provider = requested.pyStrip().lowercase(Locale.ROOT)
    if (get(provider) == null) {
        throw ApiException(400, "不支持的邮箱服务商")
    }
    if (!EMAIL_RE.matcher(normalizedEmail).matches()) {
        throw ApiException(400, "邮箱地址格式不正确")
    }
    body.provider = provider
    body.email = normalizedEmail
    val poll = if (body.pollInterval == 0L) DEFAULT_POLL_INTERVAL else body.pollInterval
    body.pollInterval = minOf(86400L, maxOf(60L, poll))
}

/** 对应 `_require_secret_method`：只支持 OAuth 的服务商不能用授权码添加。 */
private fun requireSecretMethod(provider: String) {
    val meta = get(provider)
    if (meta != null && meta.secret == null) {
        throw ApiException(400, "${meta.label} 只能通过 OAuth 登录添加，不支持授权码或密码")
    }
}

/** 对应 `_resolve_host`：自定义邮箱用用户填的主机，其他用服务商表里的。 */
private fun resolveHost(body: AccountBody): Pair<String, Long> {
    val meta = get(body.provider)
    val host: String
    val port: Long
    if (body.provider == "custom" || meta == null) {
        host = body.imapHost.pyStrip()
        port = if (body.imapPort == 0L) DEFAULT_IMAP_PORT else body.imapPort
    } else {
        host = meta.hostFor("password")
        port = meta.imapPort.toLong()
    }
    if (host.isEmpty()) {
        throw ApiException(400, "缺少 IMAP 服务器地址")
    }
    if (port !in 1L..65535L) {
        throw ApiException(400, "IMAP 端口超出范围，请填写 1-65535 之间的端口")
    }
    return host to port
}

/**
 * 对应 `_resolve_update_host`：OAuth 账户不许直接改服务商与邮箱；改登录信息必须同时给凭据。
 */
private fun resolveUpdateHost(row: Row, body: AccountBody): Pair<String, Long> {
    val rowAuthType = row.str("auth_type") ?: ""
    val rowEmail = (row.str("email") ?: "").pyStrip().lowercase(Locale.ROOT)
    if (rowAuthType == "oauth" && body.secret.isEmpty()) {
        val sameIdentity = body.provider == (row.str("provider") ?: "") && body.email == rowEmail
        if (!sameIdentity) {
            throw ApiException(400, "OAuth 账户的服务商和邮箱地址不能直接修改，请重新登录")
        }
        return (row.str("imap_host") ?: "") to (row.long("imap_port") ?: DEFAULT_IMAP_PORT)
    }
    val (host, port) = resolveHost(body)
    val changedLogin = body.provider != (row.str("provider") ?: "") ||
        body.email != rowEmail ||
        host != (row.str("imap_host") ?: "") ||
        port != (row.long("imap_port") ?: 0L)
    if (changedLogin && body.secret.isEmpty()) {
        throw ApiException(400, "修改邮箱登录信息时必须重新填写凭据")
    }
    return host to port
}

/**
 * 对应 `_probe_password_account`：填了凭据就先连一次，连不上直接 400。
 *
 * **有意偏差 1**：服务器这里把 `str(exc)` 原样拼进 detail，本机模式改用
 * [connectionErrorText] 的中文映射——Android 上拿到的 `e.message` 是 Java / Angus 的英文
 * 原文，直接给用户看既看不懂也会暴露平台细节。认证失败时补一句「请确认填写的是…」，
 * 与 `_probe_password_account` 相同。
 *
 * **有意偏差 2**：端口超出 `int` 范围时直接 400。Python 的 `socket.getaddrinfo` 会把端口
 * 按 65536 取模（`4294968289` 变成 993），真去连一次才失败；Kotlin 的 `Long.toInt()`
 * 也会截成 993，测试里探测桩一通过就会把越界端口写进库。这里不复制这种绕一圈才失败的行为：
 * 越界值本来就不是合法端口。
 */
private fun LocalApi.probePasswordAccount(body: AccountBody, host: String, port: Long) {
    if (body.secret.isEmpty()) {
        return
    }
    if (port > Int.MAX_VALUE || port < Int.MIN_VALUE) {
        throw ApiException(400, "连接测试失败: IMAP 端口超出范围，请填写 1-65535 之间的端口")
    }
    val account = SyncAccount(
        id = 0,
        provider = body.provider,
        email = body.email,
        host = host,
        port = port.toInt(),
        authType = "password",
    )
    try {
        sync.probe(account, body.secret)
    } catch (error: Exception) {
        var detail = "连接测试失败: " + connectionErrorText(error).cpSlice(0, PROBE_ERROR_CHARS)
        val meta = get(body.provider)
        if (meta?.secret != null && meta.secret.kind == APP_PASSWORD && isAuthFailure(error)) {
            detail += "。请确认填写的是「${meta.secret.inputLabel}」，不是网页登录密码"
        }
        throw ApiException(400, detail)
    }
}

/**
 * 对应 `create_account`：规范化 → 校验登录方式 → 查重 → 解析主机 → 探测 → 事务内再查重并入库
 * → 触发同步。
 *
 * **有意偏差（重复账户的竞争）**：服务器是「查重 → 探测（可能几十秒）→ 插入」，账户表又没有
 * 唯一约束，双击「添加」会插进两个相同账户。这里保留第一次查重（让明显重复的请求不必等探测），
 * 但探测之后在**同一个事务**里重新查重并插入：并发的第二个请求这次能看见第一个的写入，
 * 拿到与第一次查重相同的 409。没有唯一约束可撞，所以不再把 SQLite 错误猜成 409——
 * 磁盘满、库损坏这类真实错误一律走 500（由 [LocalApi.handle] 统一兜底，不回显内部信息）。
 *
 * 探测与触发同步都在事务外：前者会连 IMAP，后者会在另一条线程上抢数据库锁。
 */
internal fun LocalApi.createAccountRoute(call: Call): JsonElement {
    val body = accountBody(call)
    normalizeAccountBody(body)
    requireSecretMethod(body.provider)
    if (body.secret.isEmpty()) {
        throw ApiException(400, "缺少授权码/密码")
    }
    val existing = db.queryOne(
        "SELECT id FROM accounts WHERE provider=? AND lower(email)=?",
        body.provider,
        body.email,
    )
    if (existing != null) {
        throw ApiException(409, DUPLICATE_ACCOUNT)
    }
    val (host, port) = resolveHost(body)
    probePasswordAccount(body, host, port)
    val color = normalizeColor(body.color)
    // 加密在事务外做：Keystore 调用不快，没必要占着数据库锁
    val secretEnc = cipher.encrypt(body.secret)
    val createdAt = clock.now()
    val inserted = db.transaction {
        val duplicate = db.queryOne(
            "SELECT id FROM accounts WHERE provider=? AND lower(email)=?",
            body.provider,
            body.email,
        )
        if (duplicate != null) {
            throw ApiException(409, DUPLICATE_ACCOUNT)
        }
        db.execute(
            """INSERT INTO accounts(name, provider, email, imap_host, imap_port, auth_type,
                                    secret_enc, poll_interval, color, enabled, created_ts)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            body.name.ifEmpty { body.email },
            body.provider,
            body.email,
            host,
            port,
            AUTH_TYPE_PASSWORD,
            secretEnc,
            body.pollInterval,
            color,
            if (body.enabled) 1L else 0L,
            createdAt,
        )
    }
    sync.triggerAccount(Math.toIntExact(inserted.lastInsertRowid))
    return jsonOf(linkedMapOf<String, Any?>("ok" to true, "id" to inserted.lastInsertRowid))
}

/**
 * 对应 `update_account`：先按原记录裁决主机与凭据，再探测，最后在一个事务里写库。
 *
 * 换了凭据就顺手清掉 OAuth 的一整套列，与 `app.py` 的第二条 UPDATE 相同：账户从此走授权码登录。
 */
internal fun LocalApi.updateAccountRoute(call: Call): JsonElement {
    val accId = call.pathId("acc_id")
    val row = db.queryOne("SELECT * FROM accounts WHERE id=?", accId)
        ?: throw ApiException(404, "账户不存在")
    val body = accountBody(call)
    normalizeAccountBody(body)
    if (body.secret.isNotEmpty()) {
        requireSecretMethod(body.provider)
    }
    val (host, port) = resolveUpdateHost(row, body)
    probePasswordAccount(body, host, port)
    val color = normalizeColor(body.color)
    db.transaction {
        db.execute(
            """UPDATE accounts SET name=?, provider=?, email=?, imap_host=?, imap_port=?,
               poll_interval=?, color=?, enabled=? WHERE id=?""",
            body.name.ifEmpty { body.email },
            body.provider,
            body.email,
            host,
            port,
            body.pollInterval,
            color,
            if (body.enabled) 1L else 0L,
            accId,
        )
        if (body.secret.isNotEmpty()) {
            db.execute(
                """UPDATE accounts SET auth_type='password', secret_enc=?,
                   oauth_refresh_enc='', oauth_access_enc='', oauth_expires=0,
                   oauth_client_id='', oauth_scope='', oauth_reauth_required=0, last_error=''
                   WHERE id=?""",
                cipher.encrypt(body.secret),
                accId,
            )
        }
    }
    return jsonOf(linkedMapOf<String, Any?>("ok" to true))
}

/**
 * 对应 `delete_account` + `_delete_account_sync`：删账户（邮件由外键级联删除）、写审计。
 *
 * 本机独有的两步收尾（服务器没有）：
 * - 清掉 `settings.local_initial_import_<id>`：这是本机判断「首次导入不通知」的标记，
 *   账户没了它就没有意义，留着还会误伤重建后恰好同 id 的账户；
 * - 通知协调器忘掉该账户（[SyncBackend.forgetAccount]），否则它的同步状态、互斥锁和
 *   排队中的同步会一直留在内存里。这一步**必须在事务外**。
 */
internal fun LocalApi.deleteAccountRoute(call: Call): JsonElement {
    val accId = call.pathId("acc_id")
    val row = db.queryOne("SELECT email FROM accounts WHERE id=?", accId)
        ?: throw ApiException(404, "账户不存在")
    val email = row.str("email") ?: ""
    db.transaction {
        db.execute("DELETE FROM accounts WHERE id=?", accId)
        db.execute("DELETE FROM settings WHERE k=?", "$INITIAL_IMPORT_KEY_PREFIX$accId")
    }
    sync.forgetAccount(Math.toIntExact(accId))
    db.audit(
        "delete_account",
        actor = "user",
        tier = "C",
        targetIds = listOf(accId),
        reason = "删除账户 $email，本地邮件一并删除",
    )
    return jsonOf(linkedMapOf<String, Any?>("ok" to true))
}

/**
 * 对应 `sync_now`：只把账户塞进同步队列，不检查账户是否存在（与服务器一致）。
 *
 * 路径参数按 `Long` 解析。账户 id 是 SQLite 的 64 位整数，服务器收下
 * `3000000000` 也只是丢进队列、照样回 200；这里不能再用 `Math.toIntExact` 把它变成
 * 500（[SyncBackend.triggerAccount] 的参数是 `Int`）。超出 `Int` 范围的 id 不可能对应
 * 本机账户，按「不存在的账户」处理：不触发、照常返回 `ok`。
 */
internal fun LocalApi.syncNowRoute(call: Call): JsonElement {
    val accId = call.pathId("acc_id")
    if (accId in Int.MIN_VALUE.toLong()..Int.MAX_VALUE.toLong()) {
        sync.triggerAccount(accId.toInt())
    }
    return jsonOf(linkedMapOf<String, Any?>("ok" to true))
}

/**
 * 对应 `test_account`：连接失败也是 200 + `ok=false`，`msg` 用 [connectionErrorText]。
 *
 * 原始异常只记类型：异常文本里可能带凭据，也会暴露服务器平台。
 */
internal fun LocalApi.testAccountRoute(call: Call): JsonElement {
    val accId = call.pathId("acc_id")
    val row = db.queryOne("SELECT * FROM accounts WHERE id=?", accId)
        ?: throw ApiException(404, "账户不存在")
    val account = SyncAccount.fromRow(row)
    return try {
        val secret = resolveSecret(account, cipher)
        sync.probe(account, secret)
        jsonOf(linkedMapOf<String, Any?>("ok" to true, "msg" to "连接正常"))
    } catch (error: Exception) {
        log.warning("测试连接失败：account=$accId type=${error::class.java.simpleName}")
        jsonOf(linkedMapOf<String, Any?>("ok" to false, "msg" to connectionErrorText(error)))
    }
}

/** 对应 `sync_all`：把启用中的账户全部塞进同步队列。 */
internal fun LocalApi.syncAllRoute(call: Call): JsonElement {
    sync.triggerAll()
    return jsonOf(linkedMapOf<String, Any?>("ok" to true))
}

// ---------------- 批量操作 ----------------

/**
 * 对应 `batch_messages`：批量已读 / 未读 / 删除。
 *
 * 安全语义与服务器逐条相同：
 * - 受保护邮件的二次确认只对**单封**请求生效（`len(set(ids)) == 1`），批量请求带了也无效；
 * - 全部被拦截时 403 + `X-MailHub-Protected: 1`，并写一条 `allowed=0` 的审计；
 * - `server=true` 时先让 IMAP 执行（[SyncBackend.applyServerAction]），**只有服务器确认成功的
 *   那些**才改动本地状态；全部失败时本地一封都不动；
 * - 审计内容（动作名、等级、原因、可撤销与撤销载荷）与服务器逐字相同。
 */
internal fun LocalApi.batchMessagesRoute(call: Call): JsonElement {
    val body = parseBody(call.json(), BATCH_FIELDS)
    val requestedIds = body.longList("ids")
    if (requestedIds.isEmpty()) {
        return jsonOf(linkedMapOf<String, Any?>("ok" to true, "count" to 0L))
    }
    // 与服务器一样按 500 截断；非受保护邮件的动作名映射也照抄 `app.py`
    val ids = requestedIds.take(BATCH_MAX_IDS)
    val action = when (body.str("action")) {
        "delete" -> if (body.bool("server")) "purge" else "soft_delete"
        "read" -> "read"
        "unread" -> "unread"
        else -> throw ApiException(400, "不支持的动作 ${body.str("action")}")
    }
    val confirmed = body.bool("confirmed")
    val server = body.bool("server")
    val override = body.bool("override_protection") && ids.toSet().size == 1
    val messages = MessageOps.loadForPolicy(db, ids)
    // 逐封过安全策略；被拦截的进响应，放行的继续往下执行（对应 message_ops.gate）
    val (allowedRows, blocked) = MessageOps.gate(
        action,
        messages,
        actor = "user",
        confirmed = confirmed,
        overrideProtection = override,
    )
    var allowedIds: List<Long> = allowedRows.mapNotNull { (it["id"] as? Number)?.toLong() }
    if (allowedIds.isEmpty()) {
        val first = blocked.firstOrNull()?.get("reason") as? String ?: "无可执行目标"
        db.audit(action, actor = "user", targetIds = ids, allowed = false, reason = first)
        val headers = if (blocked.isNotEmpty() && blocked[0]["protected"] == true) {
            mapOf("X-MailHub-Protected" to "1")
        } else {
            emptyMap()
        }
        throw ApiException(403, "操作被安全策略拦截：$first", headers)
    }

    var errors: List<String> = emptyList()
    var undoPayload: Any? = null
    var pushAccounts: List<Int> = emptyList()
    val readStateOn = readStateSyncEnabled()
    // 不可逆的服务器动作在事务**之外**先做：只有服务器确认成功的那些才允许改动本地状态，
    // 而且这里会去连 IMAP（[SyncBackend.applyServerAction] 是阻塞的），绝不能占着数据库事务。
    val serverAction = when {
        action == "purge" -> "delete"
        server -> body.str("action")
        else -> null
    }
    var serverConfirmed: List<Long>? = null
    if (serverAction != null) {
        val result = sync.applyServerAction(allowedIds, serverAction)
        errors = result.errors
        serverConfirmed = result.succeeded
        allowedIds = result.succeeded
    }
    db.transaction {
        when (action) {
            "purge" -> {
                // 不可逆：只有服务器确认成功的那些才从本地移除。没拿到确认时 [MessageOps.finishRemoval]
                // 直接抛异常，本地一行都不会动（`LOCAL_MODE.md` 第四节规则 8）
                val removal = MessageOps.finishRemoval(
                    db,
                    clock,
                    "purge",
                    allowedIds,
                    serverConfirmed = serverConfirmed,
                )
                allowedIds = removal.first
                undoPayload = removal.second
            }
            "soft_delete" -> {
                val removal = MessageOps.finishRemoval(db, clock, "soft_delete", allowedIds)
                allowedIds = removal.first
                undoPayload = removal.second
            }
            else -> {
                if (allowedIds.isNotEmpty()) {
                    val want = if (action == "read") 0L else 1L
                    val placeholders = allowedIds.joinToString(",") { "?" }
                    db.execute(
                        "UPDATE messages SET unread=? WHERE id IN ($placeholders)",
                        *listOf<Any?>(want).plus(allowedIds).toTypedArray(),
                    )
                    if (readStateOn) {
                        if (server) {
                            // 已经直接写到了邮箱服务器，这些邮件不再有待推送的标记
                            db.execute(
                                "UPDATE messages SET flag_push=0 WHERE id IN ($placeholders)",
                                *allowedIds.toTypedArray(),
                            )
                        } else {
                            // 纯本地改动：只给状态真的变了的邮件登记待推送
                            val allowedSet = allowedIds.toSet()
                            val changed = messages.mapNotNull { message ->
                                val id = (message["id"] as? Number)?.toLong() ?: return@mapNotNull null
                                if (id !in allowedSet) return@mapNotNull null
                                val unread = (message["unread"] as? Number)?.toLong() ?: 0L
                                if (unread != want) id else null
                            }
                            pushAccounts = registerFlagPush(changed, if (want == 0L) 1 else -1)
                        }
                    }
                    // server=true 时已读状态已经写到邮箱服务器，撤销只能改回本地字段、
                    // 两边从此不一致，所以只给纯本地的已读/未读记录撤销载荷
                    if (!server) {
                        val prev = LinkedHashMap<String, Any?>()
                        val allowedSet = allowedIds.toSet()
                        for (message in messages) {
                            val id = (message["id"] as? Number)?.toLong() ?: continue
                            if (id in allowedSet) {
                                prev[id.toString()] = (message["unread"] as? Number)?.toLong() ?: 0L
                            }
                        }
                        undoPayload = linkedMapOf<String, Any?>("unread" to prev)
                    }
                }
            }
        }
    }
    for (accountId in pushAccounts) {
        sync.triggerAccount(accountId)
    }

    val protectedHit = override && action in Policy.DESTRUCTIVE_ACTIONS && messages.any { message ->
        val id = (message["id"] as? Number)?.toLong() ?: return@any false
        id in allowedIds.toSet() && Policy.isProtected(message).protected
    }
    var reason = if (protectedHit) "用户对受保护邮件单封二次确认" else "用户批量操作"
    if (errors.isNotEmpty()) {
        reason += "；${errors.size} 个账户执行失败"
    } else if (blocked.isNotEmpty()) {
        reason += "，${blocked.size} 封被策略拦截"
    }
    if (action != "purge" && action != "soft_delete" && server && allowedIds.isNotEmpty()) {
        reason += "；已同步到邮件服务器，撤销只能恢复本地状态，因此不提供撤销"
    }
    val auditId = MessageOps.recordAction(
        db,
        action,
        actor = "user",
        ids = allowedIds,
        reason = reason,
        undoPayload = undoPayload,
    )
    return jsonOf(
        linkedMapOf<String, Any?>(
            "ok" to errors.isEmpty(),
            "count" to allowedIds.size,
            "blocked" to blocked,
            "errors" to errors,
            "audit_id" to auditId,
            "reversible" to (undoPayload != null),
        ),
    )
}

/**
 * 对应 `batch_category`：批量人工修正分类，自动跳过中高风险与「可疑」邮件，可审计、可撤销。
 */
internal fun LocalApi.batchCategoryRoute(call: Call): JsonElement {
    val body = parseBody(call.json(), BATCH_CATEGORY_FIELDS)
    val category = body.str("category")
    if (category !in Rules.CATEGORIES) {
        throw ApiException(400, "非法分类")
    }
    val rawIds = body.longList("ids")
    if (rawIds.size > MessageOps.SQL_CHUNK) {
        throw ApiException(400, "单次批量改分类最多 ${MessageOps.SQL_CHUNK} 封，请分批提交")
    }
    if (rawIds.isEmpty()) {
        return jsonOf(
            linkedMapOf<String, Any?>(
                "ok" to true,
                "count" to 0L,
                "skipped" to 0L,
                "skipped_reason" to "",
                "category" to category,
            ),
        )
    }
    val nowTs = clock.now()
    val ministry = Governance.ministryForCategory(category)
    val imp = Governance.defaultImportance(category)
    val reason = "用户批量修正分类为「$category」"
    val updatedIds = ArrayList<Long>()
    val skippedIds = ArrayList<Long>()
    val prevItems = ArrayList<Map<String, Any?>>()

    db.transaction {
        for (chunk in MessageOps.chunkIds(rawIds)) {
            val ph = chunk.joinToString(",") { "?" }
            val rows = db.query(
                """SELECT id, category, importance, confidence, needs_review,
                          governance_source, governance_reason, governance_version,
                          governance_ministry, governance_action, governance_ts,
                          risk_level, risk_reasons, template_key,
                          bill_tier, bill_facets, bill_tier_locked
                   FROM messages WHERE deleted_ts=0 AND id IN ($ph)""",
                *chunk.toTypedArray(),
            )
            val eligibleRows = ArrayList<com.mailhub.core.db.Row>()
            for (r in rows) {
                val rId = r.long("id") ?: continue
                val rRisk = r.str("risk_level") ?: ""
                val rCat = r.str("category") ?: ""
                if (category != "可疑" && (rRisk in PROTECTED_RISK_LEVELS || rCat == "可疑")) {
                    skippedIds += rId
                } else {
                    eligibleRows += r
                }
            }
            val found = eligibleRows.mapNotNull { it.long("id") }
            if (found.isEmpty()) {
                continue
            }
            for (r in eligibleRows) {
                val rId = r.long("id") ?: continue
                prevItems += linkedMapOf<String, Any?>(
                    "id" to rId,
                    "category" to (r.str("category") ?: ""),
                    "importance" to (r.long("importance") ?: 0L),
                    "confidence" to (r.double("confidence") ?: 0.0),
                    "needs_review" to (r.long("needs_review") ?: 0L),
                    "governance_source" to (r.str("governance_source") ?: ""),
                    "governance_reason" to (r.str("governance_reason") ?: ""),
                    "governance_version" to (r.str("governance_version") ?: ""),
                    "governance_ministry" to (r.str("governance_ministry") ?: ""),
                    "governance_action" to (r.str("governance_action") ?: ""),
                    "governance_ts" to (r.double("governance_ts") ?: 0.0),
                    "risk_level" to (r.str("risk_level") ?: "").ifEmpty { "none" },
                    "risk_reasons" to (r.str("risk_reasons") ?: ""),
                    "template_key" to (r.str("template_key") ?: ""),
                    "bill_tier" to (r.str("bill_tier") ?: ""),
                    "bill_facets" to (r.str("bill_facets") ?: "").ifEmpty { "{}" },
                    "bill_tier_locked" to (r.long("bill_tier_locked") ?: 0L),
                )
            }
            val fph = found.joinToString(",") { "?" }
            val args = ArrayList<Any?>(9 + found.size).apply {
                add(category)
                add(imp)
                add(Governance.VERSION)
                add(ministry)
                add(reason)
                add(nowTs)
                add(category)
                add(category)
                add(category)
                addAll(found)
            }
            db.execute(
                """UPDATE messages
                   SET category=?, importance=?, confidence=1.0, needs_review=0,
                       governance_version=?, governance_ministry=?, governance_action='label_only',
                       governance_source='user', governance_reason=?, governance_ts=?,
                       bill_tier=CASE WHEN ?='账单'
                           THEN (CASE WHEN category='账单' THEN bill_tier ELSE '' END)
                           ELSE '' END,
                       bill_tier_locked=CASE WHEN ?='账单'
                           THEN (CASE WHEN category='账单' THEN bill_tier_locked ELSE 0 END)
                           ELSE 0 END,
                       bill_facets=CASE WHEN ?='账单'
                           THEN (CASE WHEN category='账单' THEN bill_facets ELSE '{}' END)
                           ELSE '{}' END
                   WHERE id IN ($fph)""",
                *args.toTypedArray(),
            )
            updatedIds += found
        }
    }
    if (category == "账单" && updatedIds.isNotEmpty()) {
        governance.retierBills(onlyMissing = true)
    }
    val skipped = skippedIds.size.toLong()
    val skippedReason = if (skipped > 0L) BATCH_CATEGORY_SKIP_REASON else ""
    val auditReason = reason + (if (skipped > 0L) "（跳过 $skipped 封中高风险或可疑邮件）" else "")
    val auditTargets = if (updatedIds.isNotEmpty()) updatedIds else skippedIds
    val undoPayload = if (prevItems.isNotEmpty()) {
        linkedMapOf<String, Any?>("items" to prevItems)
    } else {
        null
    }
    val auditId = db.audit(
        "batch_category",
        actor = "user",
        tier = "A",
        targetIds = auditTargets,
        reason = auditReason,
        allowed = updatedIds.isNotEmpty(),
        reversible = undoPayload != null,
        undoPayload = undoPayload,
    )
    return jsonOf(
        linkedMapOf<String, Any?>(
            "ok" to true,
            "count" to updatedIds.size.toLong(),
            "skipped" to skipped,
            "skipped_reason" to skippedReason,
            "category" to category,
            "audit_id" to auditId,
            "reversible" to (undoPayload != null),
        ),
    )
}

/**
 * 对应 `update_message_category`：人工修正单封邮件分类，全程可审计、可撤销。
 *
 * 与服务器一致的语义：
 * - 移出「账单」时清空 `bill_tier`、`bill_facets` 与 `bill_tier_locked`；
 * - 从非账单改入「账单」时先清掉旧等级/锁定再按当前账单策略定级；
 * - 仅在 `clear_risk=true` 且目标分类不是「可疑」时清除 `risk_level` / `risk_reasons`；
 * - 撤销载荷完整保存分类、治理、风险、模板键及账单画像字段，供 [MessageOps.undo] 还原。
 *
 * 本机差异：`:core` 未提供自定义规则表写入路由，显式传非空 `create_rule` 时返回 400（不静默忽略）。
 */
internal fun LocalApi.updateMessageCategoryRoute(call: Call): JsonElement {
    val msgId = call.pathId("msg_id")
    val body = parseBody(call.json(), CATEGORY_UPDATE_FIELDS)
    val newCat = body.str("category")
    val clearRisk = body.bool("clear_risk")
    val createRule = body.str("create_rule")
    if (newCat !in Rules.CATEGORIES) {
        throw ApiException(400, "非法分类")
    }
    if (createRule !in CATEGORY_CREATE_RULES) {
        throw ApiException(400, "create_rule 必须是 sender 或 domain")
    }
    if (createRule.isNotEmpty()) {
        throw ApiException(400, "本机模式暂不支持创建自定义规则")
    }
    val row = db.queryOne(
        """SELECT id, subject, sender_addr, body_text, category, importance, confidence,
                  needs_review, governance_source, governance_reason, governance_version,
                  governance_ministry, governance_action, governance_ts,
                  risk_level, risk_reasons, template_key, bill_tier, bill_facets, bill_tier_locked
           FROM messages WHERE id=? AND deleted_ts=0""",
        msgId,
    ) ?: throw ApiException(404, "邮件不存在")
    val prev = row.toMap()
    val nowTs = clock.now()
    var newImp = Governance.defaultImportance(newCat)
    val prevCategory = row.str("category") ?: ""
    val prevRiskLevel = row.str("risk_level") ?: ""
    val prevRiskReasons = row.str("risk_reasons") ?: ""
    if ((prevRiskLevel in PROTECTED_RISK_LEVELS || prevCategory == "可疑") &&
        newCat != "可疑" && !clearRisk
    ) {
        throw ApiException(400, "中高风险或「可疑」邮件修改分类前，请先勾选「清除风险标记」")
    }
    val newRisk = if (clearRisk && newCat != "可疑") "none" else prevRiskLevel.ifEmpty { "none" }
    val newRiskReasons = if (clearRisk && newCat != "可疑") "" else prevRiskReasons
    val prevTemplateKey = row.str("template_key") ?: ""
    val templateKey = prevTemplateKey.ifEmpty {
        Billing.templateKey(row.str("sender_addr") ?: "", row.str("subject") ?: "")
    }
    val newBillTier: String
    val newBillFacets: String
    val newBillLocked: Long
    if (newCat == "账单") {
        val billSource = LinkedHashMap<String, Any?>(prev)
        if (prevCategory != "账单") {
            billSource["bill_tier"] = ""
            billSource["bill_tier_locked"] = 0L
            newBillLocked = 0L
        } else {
            newBillLocked = row.long("bill_tier_locked") ?: 0L
        }
        billSource["template_key"] = templateKey
        val bill = governance.decideBill(
            billSource,
            cfg = governance.billConfig(),
            now = nowTs,
        )
        newBillTier = bill.tier
        newBillFacets = toJsonText(bill.facets)
        newImp = Billing.tierImportance(newBillTier, bill.facets, newImp)
    } else {
        newBillTier = ""
        newBillFacets = "{}"
        newBillLocked = 0L
    }

    var reason = "用户手动修正分类：「$prevCategory」→「$newCat」"
    if (clearRisk && newCat != "可疑" &&
        ((prevRiskLevel.isNotEmpty() && prevRiskLevel != "none") || prevCategory == "可疑")
    ) {
        reason += "（已确认非风险邮件）"
    }
    db.transaction {
        db.execute(
            """UPDATE messages
               SET category=?, importance=?, confidence=1.0, needs_review=0,
                   governance_version=?, governance_ministry=?, governance_action='label_only',
                   governance_source='user', governance_reason=?, governance_ts=?,
                   risk_level=?, risk_reasons=?, template_key=?,
                   bill_tier=?, bill_facets=?, bill_tier_locked=?
               WHERE id=?""",
            newCat,
            newImp,
            Governance.VERSION,
            Governance.ministryForCategory(newCat),
            reason,
            nowTs,
            newRisk,
            newRiskReasons,
            templateKey,
            newBillTier,
            newBillFacets,
            newBillLocked,
            msgId,
        )
    }
    val undoPayload = linkedMapOf<String, Any?>(
        "id" to msgId,
        "category" to prevCategory,
        "importance" to (row.long("importance") ?: 0L),
        "confidence" to (row.double("confidence") ?: 0.0),
        "needs_review" to (row.long("needs_review") ?: 0L),
        "governance_source" to (row.str("governance_source") ?: ""),
        "governance_reason" to (row.str("governance_reason") ?: ""),
        "governance_version" to (row.str("governance_version") ?: ""),
        "governance_ministry" to (row.str("governance_ministry") ?: ""),
        "governance_action" to (row.str("governance_action") ?: ""),
        "governance_ts" to (row.double("governance_ts") ?: 0.0),
        "risk_level" to prevRiskLevel.ifEmpty { "none" },
        "risk_reasons" to prevRiskReasons,
        "template_key" to prevTemplateKey,
        "bill_tier" to (row.str("bill_tier") ?: ""),
        "bill_facets" to (row.str("bill_facets") ?: "").ifEmpty { "{}" },
        "bill_tier_locked" to (row.long("bill_tier_locked") ?: 0L),
    )
    val auditId = db.audit(
        "change_category",
        actor = "user",
        tier = "A",
        targetIds = listOf(msgId),
        reason = reason,
        reversible = true,
        undoPayload = undoPayload,
    )
    return jsonOf(
        linkedMapOf<String, Any?>(
            "ok" to true,
            "id" to msgId,
            "category" to newCat,
            "bill_tier" to newBillTier,
            "display_category" to displayCategory(newCat, newBillTier),
            "risk_level" to newRisk,
            "audit_id" to auditId,
            "rule_id" to 0L,
        ),
    )
}

// ---------------- 回收站与撤销 ----------------

/** 对应 `restore_trash`：把回收站里的邮件恢复，返回实际恢复条数。 */
internal fun LocalApi.restoreTrashRoute(call: Call): JsonElement {
    val requestedIds = parseBody(call.json(), IDS_FIELDS).longList("ids")
    if (requestedIds.isEmpty()) {
        return jsonOf(linkedMapOf<String, Any?>("ok" to true, "count" to 0L))
    }
    val ids = requestedIds.take(BATCH_MAX_IDS)
    val restored = MessageOps.restore(db, ids)
    db.audit("restore", actor = "user", tier = "A", targetIds = ids, reason = "从回收站恢复")
    return jsonOf(linkedMapOf<String, Any?>("ok" to true, "count" to restored))
}

/**
 * 对应 `undo_action`：撤销一条可逆的审计记录。不可逆动作（purge / 发送类）一律拒绝。
 *
 * 撤销已读状态时，如果「已读状态双向同步」开着，按恢复后的状态登记待推送
 * （恢复成未读标 -1，恢复成已读标 1），与 `app.py` 的分组方式相同。
 */
internal fun LocalApi.undoActionRoute(call: Call): JsonElement {
    val auditId = call.pathId("audit_id")
    val row = db.queryOne("SELECT * FROM audit_log WHERE id=?", auditId)
        ?: throw ApiException(404, "审计记录不存在")
    if ((row.long("undone") ?: 0L) != 0L) {
        throw ApiException(400, "该操作已撤销过")
    }
    val payloadText = row.str("undo_payload") ?: ""
    if ((row.long("reversible") ?: 0L) == 0L || payloadText.isEmpty()) {
        throw ApiException(400, "动作「${row.str("action") ?: ""}」不可撤销（已在邮箱服务器上永久生效）")
    }
    val payload = try {
        Json.parseToJsonElement(payloadText).jsonObject
    } catch (error: IllegalArgumentException) {
        throw ApiException(500, "撤销载荷无法解析")
    }
    // 撤销的 SQL 全部在 MessageOps.undo 里，事务边界仍由这里掌握（与 Python 的一次 commit 对应）
    val undone = db.transaction {
        MessageOps.undoWithDetails(db, row, payload, pushReadState = readStateSyncEnabled())
    }
    val restored = undone.restored
    for (accountId in undone.pushAccounts.distinct().sorted()) {
        sync.triggerAccount(accountId)
    }
    var undoReason = "撤销审计 #$auditId（${row.str("action") ?: ""}），恢复 $restored 封"
    if (!undone.ruleNote.isNullOrEmpty()) {
        undoReason += "；${undone.ruleNote}"
    }
    db.audit(
        "undo",
        actor = "user",
        tier = "A",
        targetIds = listOf(auditId),
        reason = undoReason,
    )
    val response = linkedMapOf<String, Any?>("ok" to true, "restored" to restored)
    if (undone.ruleDeleted != null && undone.ruleNote != null) {
        response["rule_deleted"] = undone.ruleDeleted
        response["rule_note"] = undone.ruleNote
    }
    return jsonOf(response)
}

// ---------------- 治理 ----------------

/**
 * 对应 `governance_run` + `_run_governance_api`：一键执行完整自动治理。
 *
 * 与服务器的三处对应关系：
 * - 进程内已有运行（`busy`）→ **409**「已有自动分拣任务正在运行」，不是 200；
 * - 响应**不带** `alerts`：服务器用 `result.pop("alerts")` 把它取走交给推送；本机模式的
 *   通知由 App 在同步后统一处理（`LOCAL_MODE.md` 第五节），这里同样把它丢掉；
 * - 运行本身抛异常 → 500，`detail` 是固定文案「自动分拣失败」。**有意偏差**：服务器把
 *   `str(e)[:200]` 拼进 detail，本机模式的异常文本里可能有 SQL、库路径或邮件内容，
 *   一律不往响应里带（原始异常仍由 [LocalApi.handle] 记类型级别的日志）。
 */
internal fun LocalApi.governanceRunRoute(call: Call): JsonElement {
    val element = call.json()
    val days = if (element == null) 0L else parseBody(element, GOVERNANCE_RUN_FIELDS).long("days")
    val result = try {
        governance.runGovernance(
            limit = 0,
            trigger = if (days != 0L) "user-resort" else "user-one-click",
            sinceDays = days.toInt(),
        )
    } catch (error: ApiException) {
        throw error
    } catch (error: Exception) {
        throw ApiException(500, "自动分拣失败")
    }
    if (result.busy) {
        throw ApiException(409, "已有自动分拣任务正在运行")
    }
    return jsonOf(result.toMap())
}

// ---------------- 设置 ----------------

/**
 * 对应 `put_settings`，按本机语义裁剪（附录 A）。
 *
 * 与服务器相同的部分：先校验再写（校验不过时一条设置都不写），字段的取值范围与默认值、
 * 账单策略变化后重新定级，全部照 `app.py`。
 *
 * 本机模式不同的部分：
 * - 改管理密码（`new_password` 不为 null）→ 400「本机模式没有管理密码」；
 * - 凭据类字段（AI Key、Bark、Telegram 令牌、Onepush、OAuth 客户端）→ 400，**不静默忽略**：
 *   静默忽略会让用户以为保存成功；
 * - App 的 `SettingsUpdate` 只发送其余 14 个字段，这些字段的行为与服务器完全一致。
 *
 * 校验顺序也照 `app.py`：密码 → `ai_scope` → 账单等级 → 凭据 → 写库。
 */
internal fun LocalApi.putSettingsRoute(call: Call): JsonElement {
    val body = parseBody(call.json(), SETTINGS_FIELDS)
    if (body.optStr("new_password") != null) {
        throw ApiException(400, "本机模式没有管理密码")
    }
    val aiScope = body.optStr("ai_scope")
    if (aiScope != null && aiScope !in AI_SCOPES_ALL) {
        throw ApiException(400, "AI 判定范围必须是 all / uncertain / other")
    }
    for (value in listOf(body.optStr("bill_auto_renew"), body.optStr("bill_refund"))) {
        if (value != null && value !in BILL_TIERS) {
            throw ApiException(400, "账单等级只能是「重要」或「一般」")
        }
    }
    requireNoCredentialSettings(body)

    body.optBool("ai_enabled")?.let { db.setSetting("ai_enabled", if (it) "1" else "0") }
    body.optStr("ai_base_url")?.let { db.setSetting("ai_base_url", it.pyStrip()) }
    body.optStr("ai_model")?.let { db.setSetting("ai_model", it.pyStrip()) }
    body.optBool("ai_send_body")?.let { db.setSetting("ai_send_body", if (it) "1" else "0") }
    aiScope?.let { db.setSetting("ai_scope", it) }
    body.optLong("ai_backfill_days")?.let {
        db.setSetting("ai_backfill_days", minOf(365L, maxOf(0L, it)).toString())
    }
    for (key in SettingsSchema.PLAIN_KEYS) {
        val setting = SettingsSchema.SETTINGS.getValue(key)
        val raw: Any? = when (setting.kind) {
            "bool" -> body.optBool(key)
            "int" -> body.optLong(key)
            else -> body.optStr(key)
        }
        if (raw != null) db.setSetting(key, SettingsSchema.encode(key, raw))
    }
    var billChanged = false
    val billUpdates = listOf(
        "bill_amount_threshold" to body.optDouble("bill_amount_threshold")?.let {
            Py.formatG(minOf(1_000_000.0, maxOf(0.0, it)))
        },
        "bill_routine_count" to body.optLong("bill_routine_count")?.let {
            minOf(1000L, maxOf(0L, it)).toString()
        },
        "bill_auto_renew" to body.optStr("bill_auto_renew"),
        "bill_refund" to body.optStr("bill_refund"),
    )
    for ((key, value) in billUpdates) {
        if (value != null && value != db.getSetting(key, "")) {
            db.setSetting(key, value)
            billChanged = true
        }
    }
    if (billChanged) {
        // 策略变了：按已存的交易画像重新定级（不调用 AI，用户手动设定的不动）
        governance.retierBills()
    }
    return jsonOf(linkedMapOf<String, Any?>("ok" to true))
}

/**
 * 本机模式拒绝修改凭据类字段（附录 A）：返回 400，而不是静默忽略。
 *
 * 判定条件与 `put_settings` 里「这条改动会不会真的写凭据」一致：空的 Key / 空地址本来就是
 * 「不修改」，照服务器语义放行；`clear_*` 为真表示要清空，同样属于修改。
 */
private fun requireNoCredentialSettings(body: Body) {
    val touching = listOf(
        (body.optStr("ai_key") ?: "").isNotEmpty(),
        (body.optStr("notify_bark_url") ?: "").pyStrip().isNotEmpty() || body.bool("clear_notify_bark"),
        (body.optStr("notify_tg_token") ?: "").pyStrip().isNotEmpty() ||
            body.bool("clear_notify_tg_token"),
        (body.optStr("notify_onepush_config") ?: "").pyStrip().isNotEmpty() ||
            body.bool("clear_notify_onepush"),
        body.optStr("google_oauth_client_id") != null,
        (body.optStr("google_oauth_client_secret") ?: "").isNotEmpty() ||
            body.bool("clear_google_oauth_client_secret"),
        body.optStr("microsoft_oauth_client_id") != null,
        (body.optStr("microsoft_oauth_client_secret") ?: "").isNotEmpty() ||
            body.bool("clear_microsoft_oauth_client_secret"),
    )
    if (touching.any { it }) {
        throw ApiException(400, "本机模式暂不支持修改此项")
    }
}

// ---------------- RFC 8058 安全一键退订 ----------------

/** 已退订时的幂等响应，键序与 Python `unsubscribe_message` 一致。 */
private fun alreadyUnsubscribedJson(msgId: Long, doneTs: Double, host: String): JsonElement = jsonOf(
    linkedMapOf<String, Any?>(
        "ok" to true,
        "id" to msgId,
        "already_unsubscribed" to true,
        "unsubscribed_ts" to doneTs,
        "host" to host,
    ),
)

/**
 * 对应 `unsubscribe_message`：按 RFC 8058 向发件方提交安全一键退订 POST 请求。
 *
 * 硬性约束：网络 IO（[LocalApi.unsubscribeTransport]）一律在 `Db.transaction` 之外执行，
 * 避免占住单连接数据库锁；审计、异常与响应中只允许出现 `ascii_host`，绝不含退订路径或令牌。
 */
internal fun LocalApi.unsubscribeMessageRoute(call: Call): JsonElement {
    val msgId = call.pathId("msg_id")
    val body = parseBody(call.json(), UNSUBSCRIBE_FIELDS)
    val confirmed = body.bool("confirmed")

    val row = db.queryOne(
        """SELECT id, category, importance, has_attach, risk_level,
                  unsubscribe, unsubscribe_kind, unsubscribe_target, unsubscribed_ts
           FROM messages WHERE id=? AND deleted_ts=0""",
        msgId,
    ) ?: throw ApiException(404, "邮件不存在")

    val targetUrl = row.str("unsubscribe_target") ?: ""
    val host = OneClickUnsubscribe.extractAsciiHost(targetUrl)
    val doneTs = row.double("unsubscribed_ts") ?: 0.0
    if (unsubscribeThrottle.isInProgress(msgId)) {
        throw ApiException(
            409,
            jsonOf(
                linkedMapOf<String, Any?>(
                    "code" to "in_progress",
                    "message" to "该邮件正在执行退订请求，请勿重复提交",
                ),
            ),
        )
    }
    if (doneTs > 0.0) {
        return alreadyUnsubscribedJson(msgId, doneTs, host)
    }

    if ((row.str("unsubscribe_kind") ?: "") != "one_click") {
        throw ApiException(400, "该邮件不支持一键退订")
    }

    val riskLevel = row.str("risk_level") ?: ""
    val category = row.str("category") ?: ""
    if (riskLevel in PROTECTED_RISK_LEVELS || category == "可疑") {
        val reason = "安全策略拦截：中高风险或可疑邮件禁止自动退订"
        db.audit(
            "unsubscribe",
            actor = "user",
            tier = "C",
            targetIds = listOf(msgId),
            allowed = false,
            reversible = false,
            reason = reason,
        )
        throw ApiException(403, reason)
    }

    if (host.isEmpty()) {
        throw ApiException(400, "退订地址无效")
    }

    val decision = Policy.evaluate(
        "unsubscribe",
        row.toMap(),
        actor = "user",
        confirmed = confirmed,
    )
    if (!decision.allowed) {
        throw ApiException(
            409,
            jsonOf(
                linkedMapOf<String, Any?>(
                    "code" to "confirm_required",
                    "message" to "一键退订属于对外不可逆动作，请先确认",
                ),
            ),
        )
    }

    val verdict = unsubscribeThrottle.begin(msgId)
    if (!verdict.allowed) {
        if (verdict.inProgress) {
            throw ApiException(
                409,
                jsonOf(
                    linkedMapOf<String, Any?>(
                        "code" to "in_progress",
                        "message" to verdict.reason,
                    ),
                ),
            )
        }
        throw ApiException(
            429,
            verdict.reason,
            headers = mapOf("Retry-After" to verdict.retryAfter.toString()),
        )
    }

    // 本机接口会被多个线程并发调用：上面的预检可能读到另一请求成功落库之前的旧行，
    // 等那个请求释放占用后才走到 begin()。占住 in-flight 之后再读一次完成时间，杜绝重复 POST。
    // （Python 端整段预检到 begin() 之间没有 await，在单事件循环里天然原子，不需要这一步。）
    val committedTs = db.queryOne("SELECT unsubscribed_ts FROM messages WHERE id=?", msgId)
        ?.double("unsubscribed_ts") ?: 0.0
    if (committedTs > 0.0) {
        unsubscribeThrottle.finish(msgId, recordCooldown = false)
        return alreadyUnsubscribedJson(msgId, committedTs, host)
    }

    var recordCooldown = false
    var transportSucceeded = false
    val result = try {
        unsubscribeTransport.execute(targetUrl).also { transportSucceeded = true }
    } catch (_: UnsubscribeInvalidUrlException) {
        throw ApiException(400, "退订地址无效")
    } catch (_: UnsubscribeBlockedException) {
        val reason = "安全策略拦截：退订域名 $host 解析到非公网地址"
        db.audit(
            "unsubscribe",
            actor = "user",
            tier = decision.tier,
            targetIds = listOf(msgId),
            allowed = false,
            reversible = false,
            reason = reason,
        )
        throw ApiException(403, reason)
    } catch (_: UnsubscribeTimeoutException) {
        recordCooldown = true
        val reason = "向 $host 发送一键退订超时"
        db.audit(
            "unsubscribe",
            actor = "user",
            tier = decision.tier,
            targetIds = listOf(msgId),
            allowed = true,
            reversible = false,
            reason = reason,
        )
        throw ApiException(504, reason)
    } catch (e: UnsubscribeUpstreamException) {
        recordCooldown = true
        val reason = "向 $host 发送一键退订失败：${e.reason}"
        db.audit(
            "unsubscribe",
            actor = "user",
            tier = decision.tier,
            targetIds = listOf(msgId),
            allowed = true,
            reversible = false,
            reason = reason,
        )
        throw ApiException(502, reason)
    } finally {
        if (!transportSucceeded) {
            unsubscribeThrottle.finish(msgId, recordCooldown = recordCooldown)
        }
    }

    val nowTs = clock.now()
    try {
        db.transaction {
            db.execute("UPDATE messages SET unsubscribed_ts=? WHERE id=?", nowTs, msgId)
            db.audit(
                "unsubscribe",
                actor = "user",
                tier = decision.tier,
                targetIds = listOf(msgId),
                allowed = true,
                reversible = false,
                reason = "已向 ${result.host} 发送 RFC 8058 一键退订请求（HTTP ${result.statusCode}）",
            )
        }
        return jsonOf(
            linkedMapOf<String, Any?>(
                "ok" to true,
                "id" to msgId,
                "already_unsubscribed" to false,
                "unsubscribed_ts" to nowTs,
                "host" to result.host,
            ),
        )
    } finally {
        // 保持 in-flight 到幂等标记与审计落库，避免网络完成和写库之间再次发出 POST。
        unsubscribeThrottle.finish(msgId, recordCooldown = false)
    }
}

// ---------------- 本机语义（附录 A） ----------------

/** 对应 `login` 的位置，但本机模式不需要登录：400「本机模式不需要登录」。 */
internal fun LocalApi.localLoginRoute(call: Call): JsonElement =
    throw ApiException(400, "本机模式不需要登录")

/** 对应 `logout`：什么都不用做，数据留在本机。 */
internal fun LocalApi.localLogoutRoute(call: Call): JsonElement =
    jsonOf(linkedMapOf<String, Any?>("ok" to true))

/** 对应 `delete_session` / `revoke_all_sessions`：本机只有这一个设备，没有可吊销的会话。 */
internal fun LocalApi.localNoOtherDevicesRoute(call: Call): JsonElement =
    throw ApiException(400, "本机模式没有其他设备")

/** 对应 `notify_test`：本机模式的通知走系统通知，没有可测试的推送通道。 */
internal fun LocalApi.localNotifyTestRoute(call: Call): JsonElement =
    throw ApiException(400, "本机模式使用系统通知")

/** 对应 OAuth 登录的四个入口（`/api/oauth/start` 等）：P0 一律不支持。 */
internal fun LocalApi.localOauthUnsupportedRoute(call: Call): JsonElement =
    throw ApiException(400, LOCAL_OAUTH_UNSUPPORTED)

// ---------------- 小工具 ----------------

/** 对应 `oauth_auth.normalize_color`：不合法（含 CSS 注入尝试）时退回默认的浅蓝。 */
private fun normalizeColor(value: String): String =
    if (COLOR_RE.matcher(value).matches()) value else DEFAULT_ACCOUNT_COLOR

/** 对应 `ai.AI_SCOPES`。 */
private val AI_SCOPES_ALL = listOf("all", "uncertain", "other")

/** 对应 `billing.TIERS`；写死在接口层，避免把账单模块的内部细节带进请求校验。 */
private val BILL_TIERS = listOf("重要", "一般")

/** `accounts.poll_interval` 的默认值，对应 `AccountBody.poll_interval = 300`。 */
private const val DEFAULT_POLL_INTERVAL = 300L

/** IMAP 默认端口，对应 `AccountBody.imap_port = 993`。 */
private const val DEFAULT_IMAP_PORT = 993L

/** 账户默认颜色，对应 `AccountBody.color` 与 `oauth_auth.normalize_color` 的兜底。 */
private const val DEFAULT_ACCOUNT_COLOR = "#38bdf8"

/** `accounts.auth_type` 的授权码分支。 */
private const val AUTH_TYPE_PASSWORD = "password"

/** 单封与批量改分类需要显式确认的中高风险级别。 */
internal val PROTECTED_RISK_LEVELS = setOf("medium", "high")

/** 「连接测试失败」里原始说明最多保留多少字，对应 `str(exc)[:150]`。 */
private const val PROBE_ERROR_CHARS = 150
