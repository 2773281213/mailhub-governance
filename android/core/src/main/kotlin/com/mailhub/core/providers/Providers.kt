package com.mailhub.core.providers

import com.mailhub.core.text.pyStrip

/**
 * 邮箱服务商注册表：每个服务商的域名、IMAP 主机和可用的认证方式只在这里定义。
 * 对应 `providers.py`，字段名与顺序一一对应，行为（含服务商顺序）也必须一致。
 *
 * 认证方式只有四种，前后端统一用这几个名字：
 * - [OAUTH_BROWSER]  浏览器 OAuth 登录（Gmail / Outlook 用授权码 + PKCE，网易用合作方 implicit flow）
 * - [OAUTH_DEVICE]   设备码登录（Outlook）
 * - [APP_PASSWORD]   服务商生成的授权码 / 应用专用密码 / 客户端专用密码
 * - [PASSWORD]       自定义 IMAP 的普通密码
 *
 * 账户表里的 auth_type 仍只区分 "oauth" 和 "password"（后两种都按密码登录 IMAP）。
 * OAuth 是否可用取决于部署者是否配置了自有客户端，由 `oauth_auth` 判断。
 */
const val OAUTH_BROWSER: String = "oauth_browser"
const val OAUTH_DEVICE: String = "oauth_device"
const val APP_PASSWORD: String = "app_password"
const val PASSWORD: String = "password"

/** 以密码登录 IMAP 的两种方式。 */
val SECRET_METHODS: List<String> = listOf(APP_PASSWORD, PASSWORD)

/**
 * 以密码登录 IMAP 的方式：授权码、应用专用密码或普通密码。对应 `providers.SecretAuth`。
 *
 * @param kind [APP_PASSWORD] 或 [PASSWORD]
 * @param inputLabel 输入框标题
 * @param setupUrl 去哪里开启 IMAP / 生成授权码
 * @param setupLabel 打开 [setupUrl] 的按钮文案
 * @param steps 操作步骤
 * @param prereqLinks 在 [setupUrl] 之前要先打开的页面，例如 Gmail 需要先开启两步验证：(标题, 地址)
 * @param troubleshoot 常见报错的解释
 */
data class SecretAuth(
    val kind: String,
    val inputLabel: String,
    val setupUrl: String = "",
    val setupLabel: String = "",
    val steps: List<String> = emptyList(),
    val prereqLinks: List<Pair<String, String>> = emptyList(),
    val troubleshoot: String = "",
)

/**
 * 一个邮箱服务商。对应 `providers.Provider`。
 *
 * @param domains 自动识别用的域名；企业自有域名留空
 * @param oauth "" 表示不支持 OAuth；"standard" 为 Google/Microsoft 授权码流程；"netease" 为网易合作方流程
 * @param oauthImapHost 网易 OAuth 账户连接 imapmail.* 主机，授权码账户连接 imap.* 主机
 * @param oauthMissingHint 部署者没有配置 OAuth 客户端时给用户的提示
 * @param neteaseWeb 网易授权入口所在的网页域名
 * @param sendImapId 认证后发送 RFC 2971 ID（网易不发会返回 Unsafe Login）
 */
data class Provider(
    val key: String,
    val label: String,
    val imapHost: String,
    val domains: List<String> = emptyList(),
    val imapPort: Int = 993,
    val secret: SecretAuth? = null,
    val oauth: String = "",
    val oauthLabel: String = "",
    val deviceFlow: Boolean = false,
    val oauthImapHost: String = "",
    val oauthMissingHint: String = "",
    val neteaseWeb: String = "",
    val sendImapId: Boolean = false,
    val note: String = "",
) {

    /** 对应 `Provider.host_for`：OAuth 账户连网易的 imapmail.* 主机。 */
    fun hostFor(authType: String): String {
        if (authType == "oauth" && oauthImapHost.isNotEmpty()) return oauthImapHost
        return imapHost
    }

    /** 对应 `Provider.netease_authorize_url`：只有网易服务商给授权入口。 */
    val neteaseAuthorizeUrl: String
        get() = if (oauth != "netease") {
            ""
        } else {
            "$neteaseWeb/fgw/mailsrv-oauth2-fapi/oauth2/authorize/entry"
        }
}

private val NETEASE_STEPS = listOf(
    "登录网页版邮箱 → 设置 → POP3/SMTP/IMAP，开启 IMAP/SMTP 服务",
    "按提示生成「客户端授权密码」（不是网页登录密码）",
    "回到这里，用完整邮箱地址和授权密码登录",
)

/**
 * 网易系列服务商。域名、授权入口和 imapmail 主机来自 Outlook Android 5.2606.0 的 NetEase.kt，
 * 授权密码用的 imap 主机来自网易邮箱大师；不要凭记忆改动。
 */
private fun netease(
    key: String,
    label: String,
    domain: String,
    web: String,
    imapHost: String,
    oauthImapHost: String,
): Provider = Provider(
    key = key,
    label = label,
    domains = listOf(domain),
    imapHost = imapHost,
    secret = SecretAuth(
        kind = APP_PASSWORD,
        inputLabel = "网易客户端授权密码",
        setupUrl = "$web/",
        setupLabel = "打开网易邮箱设置",
        steps = NETEASE_STEPS,
    ),
    oauth = "netease",
    oauthLabel = "使用网易邮箱登录",
    oauthImapHost = oauthImapHost,
    neteaseWeb = web,
    sendImapId = true,
)

/** 服务商列表，顺序与 `providers._ALL` 相同（`detect` 依赖这个顺序）。 */
val PROVIDERS_ALL: List<Provider> = listOf(
    Provider(
        key = "qq",
        label = "QQ 邮箱",
        domains = listOf("qq.com", "foxmail.com"),
        imapHost = "imap.qq.com",
        secret = SecretAuth(
            kind = APP_PASSWORD,
            inputLabel = "QQ 邮箱授权码",
            setupUrl = "https://mail.qq.com/",
            setupLabel = "打开 QQ 邮箱",
            steps = listOf(
                "登录网页版 QQ 邮箱 → 设置 → 账号，开启 IMAP/SMTP 服务",
                "按提示生成 16 位「授权码」",
            ),
        ),
        note = "QQ 邮箱的 IMAP 只接受授权码；QQ 密码和 QQ 互联登录都不能用于 IMAP。",
    ),
    netease("163", "网易 163", "163.com", "https://mail.163.com", "imap.163.com", "imapmail.163.com"),
    netease("126", "网易 126", "126.com", "https://mail.126.com", "imap.126.com", "imapmail.126.com"),
    netease(
        "yeah", "网易 yeah.net", "yeah.net", "https://mail.yeah.net", "imap.yeah.net", "imapmail.yeah.net",
    ),
    netease("188", "网易 188", "188.com", "https://mail.188.com", "imap.188.com", "imapmail.188.com"),
    netease(
        "vip163", "网易 VIP 163", "vip.163.com", "https://vip.163.com",
        "imap.vip.163.com", "imapmail.vip.163.com",
    ),
    netease(
        "vip126", "网易 VIP 126", "vip.126.com", "https://vip.126.com",
        "imap.vip.126.com", "imapmail.vip.126.com",
    ),
    // APK 只给出 vip.188.com 的授权入口，OAuth 的 IMAP 仍复用 188 的 imapmail 主机
    netease(
        "vip188", "网易 VIP 188", "vip.188.com", "https://vip.188.com",
        "imap.vip.188.com", "imapmail.188.com",
    ),
    Provider(
        key = "exmail",
        label = "腾讯企业邮",
        imapHost = "imap.exmail.qq.com",
        secret = SecretAuth(
            kind = APP_PASSWORD,
            inputLabel = "企业邮客户端专用密码",
            setupUrl = "https://exmail.qq.com/",
            setupLabel = "打开腾讯企业邮",
            steps = listOf(
                "登录企业邮网页版 → 设置 → 客户端专用密码，生成一个专用密码",
                "回到这里，用完整邮箱地址和专用密码登录",
            ),
        ),
        note = "企业自有域名无法自动识别，请在服务商里手动选择「腾讯企业邮」。",
    ),
    Provider(
        key = "qiye163",
        label = "网易企业邮",
        imapHost = "imap.qiye.163.com",
        sendImapId = true,
        secret = SecretAuth(
            kind = APP_PASSWORD,
            inputLabel = "企业邮客户端授权密码",
            setupUrl = "https://qiye.163.com/",
            setupLabel = "打开网易企业邮",
            steps = listOf(
                "请管理员在网易企业邮后台开启 IMAP/SMTP",
                "在邮箱设置里生成客户端授权密码",
                "回到这里，用完整邮箱地址和授权密码登录",
            ),
        ),
        note = "企业自有域名无法自动识别，请在服务商里手动选择「网易企业邮」。",
    ),
    Provider(
        key = "gmail",
        label = "Gmail",
        domains = listOf("gmail.com", "googlemail.com"),
        imapHost = "imap.gmail.com",
        secret = SecretAuth(
            kind = APP_PASSWORD,
            inputLabel = "Google 应用专用密码（16 位）",
            setupUrl = "https://myaccount.google.com/apppasswords",
            setupLabel = "创建应用专用密码",
            steps = listOf(
                "先为 Google 账号开启两步验证（没开时创建页面会提示「您的账号不支持您正在尝试的设置」）",
                "在应用专用密码页面随便填一个名称（如 MailHub）并创建",
                "把显示的 16 位密码粘贴到下方，空格可以不删",
            ),
            prereqLinks = listOf("开启两步验证" to "https://myaccount.google.com/signinoptions/twosv"),
            troubleshoot = "开启两步验证后仍提示不支持：工作或学校账号可能被管理员禁用了应用专用密码；" +
                "两步验证只用安全密钥、或开启了高级保护的账号也无法创建。这些账号请改用 Google 登录。",
        ),
        oauth = "standard",
        oauthLabel = "使用 Google 登录",
        oauthMissingHint = "不想开两步验证？管理员在「设置 → Google 登录导入」填写本站的 Google OAuth 客户端后，" +
            "这里会出现「使用 Google 登录」，直接用 Google 账号授权即可添加。",
    ),
    Provider(
        // IMAP OAuth 需要向 Yahoo 商务申请批准，不对普通开发者开放，因此只支持应用专用密码。
        // Yahoo! JAPAN（yahoo.co.jp）是独立服务、服务器不同，不在此列。
        key = "yahoo",
        label = "Yahoo 邮箱",
        imapHost = "imap.mail.yahoo.com",
        domains = listOf(
            "yahoo.com", "ymail.com", "rocketmail.com", "myyahoo.com",
            "yahoo.co.uk", "yahoo.ca", "yahoo.com.au", "yahoo.co.nz", "yahoo.ie", "yahoo.co.in",
            "yahoo.com.sg", "yahoo.com.my", "yahoo.com.ph", "yahoo.co.id", "yahoo.com.vn",
            "yahoo.com.hk", "yahoo.com.tw", "yahoo.co.th", "yahoo.fr", "yahoo.de", "yahoo.it",
            "yahoo.es", "yahoo.se", "yahoo.gr", "yahoo.com.br", "yahoo.com.mx", "yahoo.com.ar",
        ),
        secret = SecretAuth(
            kind = APP_PASSWORD,
            inputLabel = "Yahoo 应用专用密码",
            setupUrl = "https://login.yahoo.com/account/security",
            setupLabel = "打开 Yahoo 账户安全",
            steps = listOf(
                "登录 Yahoo 账户安全页面，在「外部连接」中选择「生成应用专用密码」",
                "随便填一个应用名称（如 MailHub）并生成",
                "把生成的密码粘贴到下方（不是 Yahoo 登录密码）",
            ),
            troubleshoot = "生成页面打不开或提示异常时，换一个最近常用、已登录 Yahoo 的浏览器再试，" +
                "不要用无痕模式。",
        ),
        note = "Yahoo 的 IMAP 只接受应用专用密码，账户登录密码不能用于 IMAP。",
    ),
    Provider(
        key = "outlook",
        label = "Outlook / Hotmail",
        domains = listOf("outlook.com", "hotmail.com", "live.com", "msn.com"),
        imapHost = "outlook.office365.com",
        oauth = "standard",
        oauthLabel = "使用 Microsoft 登录",
        deviceFlow = true,
        note = "Microsoft 已停用个人邮箱的 IMAP 密码登录，只能通过 OAuth 添加。",
        oauthMissingHint = "管理员在「设置 → Microsoft 登录导入」填写自己在 Microsoft Entra 注册的应用后即可添加；" +
            "只填 Client ID 就能用设备码登录，不需要 Client Secret。",
    ),
    Provider(
        key = "icloud",
        label = "iCloud 邮箱",
        domains = listOf("icloud.com", "me.com", "mac.com"),
        imapHost = "imap.mail.me.com",
        secret = SecretAuth(
            kind = APP_PASSWORD,
            inputLabel = "Apple App 专用密码",
            setupUrl = "https://account.apple.com/",
            setupLabel = "打开 Apple 账户管理",
            steps = listOf(
                "先确保 Apple 账户已开启双重认证",
                "登录 account.apple.com → 登录和安全 → App 专用密码，生成一个专用密码",
                "回到这里，填写完整邮箱地址并将生成的 App 专用密码粘贴到下方",
            ),
            troubleshoot = "Apple 官方说明（HT202304）中 IMAP 用户名通常填 @ 前的名称，无法连接时改用完整邮箱地址；" +
                "本程序统一使用所填完整邮箱地址（email 字段）作为 IMAP 登录名。" +
                "若使用历史 @me.com / @mac.com 别名认证失败，请改填 Apple 账户主 @icloud.com 完整地址；" +
                "若确认 App 专用密码无误仍被拒绝，说明该账号仅接受不含 @ 的短用户名，当前版本暂不支持拆分登录名。",
        ),
        note = "iCloud 邮件的第三方 IMAP 只接受 Apple 生成的 App 专用密码，不能使用 Apple 账户主密码。",
    ),
    Provider(
        key = "aliyun",
        label = "阿里云邮箱",
        domains = listOf("aliyun.com"),
        imapHost = "imap.aliyun.com",
        secret = SecretAuth(
            kind = APP_PASSWORD,
            inputLabel = "阿里云邮箱三方客户端安全密码",
            setupUrl = "https://mail.aliyun.com/",
            setupLabel = "打开阿里云邮箱",
            steps = listOf(
                "登录网页版阿里云邮箱 → 设置 → 账户与安全，确认已开启 IMAP/SMTP 服务",
                "在「三方客户端安全密码」中生成新密码，回到这里用完整邮箱地址和安全密码登录",
            ),
            troubleshoot = "开启了三方客户端安全密码的账号不能使用网页登录密码连接 IMAP。",
        ),
        note = "推荐使用三方客户端安全密码登录 IMAP。",
    ),
    Provider(
        key = "alimail",
        label = "阿里企业邮",
        imapHost = "imap.qiye.aliyun.com",
        secret = SecretAuth(
            kind = APP_PASSWORD,
            inputLabel = "阿里企业邮三方客户端安全密码",
            setupUrl = "https://qiye.aliyun.com/",
            setupLabel = "打开阿里企业邮",
            steps = listOf(
                "请确认企业管理员已允许开启 IMAP/SMTP 与第三方客户端登录",
                "登录阿里企业邮网页版 → 设置 → 账户与安全 → 三方客户端安全密码，生成专用密码",
                "回到这里，用完整邮箱地址和安全密码登录",
            ),
            troubleshoot = "若提示账号或密码错误，请确认管理员已在企业后台开启该账号的 IMAP 服务，且填写的是三方客户端安全密码而非网页密码。",
        ),
        note = "企业自有域名无法自动识别，请在服务商里手动选择「阿里企业邮」。",
    ),
    Provider(
        key = "fastmail",
        label = "Fastmail",
        domains = listOf("fastmail.com", "fastmail.fm", "messagingengine.com"),
        imapHost = "imap.fastmail.com",
        secret = SecretAuth(
            kind = APP_PASSWORD,
            inputLabel = "Fastmail 应用专用密码（App Password）",
            setupUrl = "https://app.fastmail.com/settings/security/integrations",
            setupLabel = "创建 Fastmail 应用密码",
            steps = listOf(
                "登录 Fastmail 网页版 → Settings → Privacy & Security → Integrations（或 Connected apps & API tokens）",
                "点击 New app password，勾选 Mail（IMAP）权限并生成专用密码",
                "把生成的应用专用密码粘贴到下方（普通登录密码无法用于 IMAP）",
            ),
            troubleshoot = "Fastmail 强制第三方 IMAP 客户端使用独立的 App Password，填入主登录密码会直接认证失败。",
        ),
        note = "Fastmail 的 IMAP 只接受 App Password；使用自有域名或其他 Fastmail 别名域时请手动选择「Fastmail」。",
    ),
    Provider(
        key = "zoho",
        label = "Zoho 邮箱",
        domains = listOf("zohomail.com", "zoho.com"),
        imapHost = "imap.zoho.com",
        secret = SecretAuth(
            kind = APP_PASSWORD,
            inputLabel = "Zoho 应用专用密码（未开两步验证可填邮箱密码）",
            setupUrl = "https://accounts.zoho.com/",
            setupLabel = "打开 Zoho 账户安全",
            steps = listOf(
                "先在 Zoho 网页邮箱「设置 → 邮件账户 → IMAP 访问」中勾选开启 IMAP",
                "如账号已开启两步验证，前往 Zoho 账户「安全 → 应用专用密码」生成专用密码",
                "回到这里，用完整邮箱地址和专用密码登录",
            ),
            prereqLinks = listOf("开启 Zoho Mail IMAP 访问" to "https://mail.zoho.com/"),
            troubleshoot = "登录被拒绝或提示 IMAP 未启用时：请先在 Zoho 网页邮箱确认已勾选「IMAP 访问」" +
                "（部分免费版计划需升级才支持 IMAP）；开启两步验证的账号必须使用应用专用密码，" +
                "区域账号请前往对应站点（如 accounts.zoho.com.cn / accounts.zoho.eu）生成。",
        ),
        note = "此预设适用于国际站个人邮箱（imap.zoho.com）；企业自有域名（imappro.zoho.com）" +
            "或中国区/欧洲区等节点（如 imap.zoho.com.cn / imappro.zoho.com.cn / imap.zoho.eu）" +
            "请改选「自定义 IMAP」手动填写对应服务器地址。",
    ),
    Provider(
        key = "custom",
        label = "自定义 IMAP",
        imapHost = "",
        secret = SecretAuth(kind = PASSWORD, inputLabel = "邮箱密码或服务商要求的应用专用密码"),
        note = "填写支持 IMAP SSL 的服务器地址和端口。",
    ),
)

/** `providers.PROVIDERS`：按 key 索引，保留列表顺序。 */
val PROVIDERS: Map<String, Provider> = PROVIDERS_ALL.associateBy { it.key }

/** 对应 `providers.get(key)`：key 去空白、转小写后查表；查不到返回 null。 */
fun get(key: String?): Provider? = PROVIDERS[(key ?: "").pyStrip().lowercase()]

/**
 * 对应 `providers.detect(email_addr)`：按邮箱域名识别服务商，识别不出来时返回 "custom"。
 *
 * Python 用的是 `rpartition('@')[2]`：没有 `@` 时它返回**整个字符串**（不是空串），
 * 所以 `detect("qq.com")` 得到 `"qq"`。这里照抄，不要改回「找不到 @ 就当空域名」。
 */
fun detect(emailAddr: String?): String {
    val text = (emailAddr ?: "").pyStrip().lowercase()
    val domain = text.substring(text.lastIndexOf('@') + 1)
    for (provider in PROVIDERS_ALL) {
        if (domain in provider.domains) return provider.key
    }
    return "custom"
}

/** 对应 `providers.needs_imap_id(key)`：认证后是否要发 RFC 2971 ID。 */
fun needsImapId(key: String?): Boolean = get(key)?.sendImapId ?: false

/** 对应 `providers.netease_keys()`：所有走网易合作方 OAuth 流程的服务商 key。 */
fun neteaseKeys(): List<String> = PROVIDERS_ALL.filter { it.oauth == "netease" }.map { it.key }
