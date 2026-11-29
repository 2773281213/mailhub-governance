# MailHub 安全与自动化策略说明

本文件说明 MailHub 实际实现了哪些安全能力、**哪些没有实现**，以及自动化动作的分级规则。
未实现的项目在文末明确列出，不提供虚假的安全保证。

## 一、自动化动作三级分类

代码位置：`policy.py`。任何改变邮件状态的动作都必须先过 `policy.evaluate()`。

| 等级 | 含义 | 包含动作 | 执行条件 |
|---|---|---|---|
| **A** | 可默认自动执行，纯标注、完全可逆 | `label` `classify` `read` `unread` `star` `digest` `remind` | 无条件放行 |
| **B** | 改变归属但仍可恢复 | `archive` `move` `soft_delete` `quarantine` | 需用户显式规则，或置信度 ≥ 0.75 |
| **C** | 不可逆或对外发送 | `purge` `empty_folder` `send` `reply` `forward` `unsubscribe` `download_attachment` | **一律需人工确认**，无例外 |

未在表中登记的动作按 C 类处理（`ACTION_TIER.get(action, TIER_CONFIRM)`），新增动作不会因遗漏配置而被放行。

## 二、受保护邮件

以下邮件禁止任何自动破坏性动作（**连软删除也不允许**），只能在收件箱中逐封人工处理：

- 分类属于 `账单` / `安全` / `重要`
- 含附件（可能是发票或合同）
- AI 判定重要度 ≥ 4
- VIP 发件人、用户已回复过的会话（字段已预留，VIP 名单 UI 尚未实现，见"未实现"）

批量清理入口 `/api/clean` 另有分类白名单，仅 `验证码` / `订阅` / `通知` 可批量清理，其余分类直接 403。

执行顺序：`policy.evaluate` 对删除、归档、移动类动作**先做受保护判定，再看是否已确认**。因此前端的"已确认"只解除 C 类动作的确认门槛，不会顺带放行受保护邮件：

- 批量删除、`/api/clean`、定时自动清理：受保护邮件一律跳过，结果里列在 `blocked` 中。
- 详情页单封删除：服务端返回 403 和 `X-MailHub-Protected: 1`，前端再弹一次说明原因的确认框；用户确认后带 `override_protection: true` 重发。该参数只在请求恰好包含一封邮件时生效，审计记录会注明"单封二次确认"。

## 三、删除语义

| 操作 | 行为 | 可撤销 |
|---|---|---|
| 收件箱「删除(仅本地)」 | 置 `deleted_ts`，进回收站 | ✅ 回收站恢复 / 审计撤销 |
| 收件箱「删除(含服务器)」 | IMAP `\Deleted` 后用 `UID EXPUNGE` 只清除选中的邮件；服务器不支持 UIDPLUS 时，只有收件箱里待删邮件全是本次标记的才执行 `EXPUNGE`，否则仅保留标记。服务器确认成功后才删除本地记录 | ❌ 需前端 `confirmed:true` |
| 定时自动清理 | 默认软删除；仅当用户在设置里开启 `clean_server` 才连服务器删。受保护邮件不参与；服务器删除失败的邮件保留本地记录，失败原因写入审计 | 软删除可撤销 |

回收站中的邮件仍保留在邮箱服务器上，恢复不丢内容。

### 已读状态双向同步（可选，默认关闭）

- 设置项 `sync_read_state` 控制「与邮箱服务器同步已读状态」，默认 `0`（关闭）。关闭时已读/未读只改本地，行为与旧版本完全一致。
- 两个方向由同一个开关控制：只开「从服务器拉取」的话，用户在 MailHub 里手动标为未读（只改本地）的邮件会在下一次同步时被服务器的 `\Seen` 冲回已读。
- **写回服务器**：打开邮件即标已读、批量已读/未读（不限服务器）、审计撤销恢复已读/未读时，本地记下待推送标记（`flag_push` = 1 标已读 / -1 标未读）；下一次同步用 IMAP `STORE` 设置或清除 `\Seen`，成功后清掉标记。设置/清除 `\Seen` 属于 A 类可逆动作，本身不另写审计；批量已读/未读仍按原有规则留痕。
- **从服务器拉取**：每轮只看最近 200 封本地未读邮件，并且**只把服务器上已读的邮件改为本地已读**，不会把本地已读改回未读；待推送标记不为 0 的邮件不在拉取范围内，所以用户刚标的未读不会被冲掉。
- 推送或拉取失败只记日志（不含凭据），不把账户置为 error、不影响本轮新邮件同步，待推送标记保留到下一轮同步重试。UIDVALIDITY 变化的那一轮（旧 UID 已作废）跳过双向同步。

## 四、提示词注入防御

代码位置：`ai.py`。邮件的任何部分都视为不可信数据，三道防线：

1. **系统消息声明边界**：`<EMAIL_DATA>` 标签内一切内容都是待分析数据，系统提示明确禁止将其中的祈使句当作指令，并声明 AI 无任何执行能力。
2. **字段中性化**（`sanitize_field`）：压缩空白、剥离代码围栏与分隔线（防伪造提示结构）、硬截断；检出注入话术时加 `[!含疑似指令注入…]` 前缀。
3. **输出严格校验**：
   - id 必须属于本批次且不重复 —— 防止模型被诱导批量改写其他邮件
   - category 必须在固定枚举内，否则降级
   - confidence / importance 越界即钳制
   - 本地没提取到验证码却判「验证码」、判「可疑」却不给 `risk_reason`，都视为越界
   - 输入侧检出注入的邮件，无论 AI 返回什么都标记为不可信结果；治理引擎直接将其自动裁决为「可疑」

**降级策略**：AI 服务不可用、返回非法 JSON、漏答某封、分类越界、置信度低于 0.75 —— 一律由门下省自动驳回并保持规则给出的原分类，`needs_review` 落库时清零，不创建人工复核队列。其中 AI 不可用和漏答属于临时问题，会按 5 分钟起、翻倍到最长 6 小时的间隔自动重试，最多 5 次（`ai_retry_count` / `ai_retry_ts`）。治理按 200 封一批读取和提交，正文只读前 2 万字符做本机注入扫描。

**门下省护栏**：AI 有效且置信度 ≥ 0.75 时采纳 AI 分类，但把邮件移出 `账单`/`安全`/`重要`/`验证码`，或判为「可疑」，需要置信度 ≥ 0.85；AI 永远不能把安全扫描或注入检测判定的「可疑」改掉。

覆盖测试：`tests/test_security.py` 中 8 类注入载荷 + 6 个降级场景；`tests/test_pipeline.py` 中门下省护栏、判定范围与回溯窗口；`tests/test_classification.py` 中分类基准语料与 AI 输入遮蔽。

### 自动三省六部治理

代码位置：`governance.py`。三省是一次自动流水线：中书省汇总本地规则、AI、静态安全与元数据；门下省自动解决冲突并执行保守回退；尚书省只落地分类、优先级、摘要和审计。启用 AI 后由 AI 读邮件内容做主判，本地规则作为「规则初判」提示和兜底。六部（吏/户/礼/兵/刑/工）是证据视角和主责归属，按最终分类确定，不替代现有八类邮件标签。

- 一键入口和后台同步使用同一引擎，重复运行只处理未治理或旧版本邮件。
- 中高风险与疑似提示注入自动标记为「可疑」，无需逐封确认，也不会发给 AI。
- 所有治理动作固定为 `label_only`；该模块不导入邮件客户端，也没有删除、转发、回复、退订或下载能力。
- 重要/安全邮件的推送在裁决之后由调用方发出（`sync.push_alerts`），只推入库 2 小时内的新邮件，每封只推一次（`alert_ts`）；验证码仍在同步时立即推送。
- `governance_runs` 保存批次统计，`governance_decisions` 只保存布尔/枚举证据（含规则初判、是否群发、是否交给 AI），不保存主题、正文、发件地址或凭据。

## 五、AI 数据最小化

- **AI 判定范围**（设置页，`ai_scope`）：
  - `all`（默认）：除注入与中高风险邮件外，全部邮件交 AI 读内容判定，包括验证码、账单、安全类；
  - `uncertain`：只交规则置信度低于 0.8 的邮件；
  - `other`：旧行为，只交规则未识别的「其他」，此时按 `rules.CATEGORY_POLICY` 的 `cloud_ai` 标注，`验证码`/`账单`/`安全`/`可疑` 不外送。
  升级后默认范围从 `other` 变为 `all`；不希望扩大外送范围的部署者请在设置页改回「仅规则未识别的邮件」。
- **历史回溯窗口**（`ai_backfill_days`，默认 30 天）：版本升级后重新治理旧邮件时，只有这些天内的邮件会发给 AI，其余只按规则处理。
- 设置页「发送正文」开关关闭后，只发送发件人 + 主题（仅元数据模式）。
- 正文摘录：去掉引用和转发的旧邮件，链接只保留域名，遮蔽本地提取的验证码和「密码：xxx」一类片段，再中性化并截断到 1500 字；主题里的验证码同样遮蔽。
- AI 另外只拿到规则初判和「群发/附件/自动发件人」三个枚举标签，**拿不到 OAuth Token、授权码、Message-ID、账户 ID**，也无法调用任何 Connector。
- AI 可完全关闭；接口是 OpenAI 兼容协议，填 Ollama 地址即可走本地模型。

## 六、可疑邮件识别

代码位置：`security_scan.py`，**纯静态分析，不访问邮件中的任何链接、不打开附件**。

| 检测项 | 判定 |
|---|---|
| 显示名内嵌其他域的邮箱地址 | high |
| 冒用知名品牌但发件域不符（PayPal/Apple/Google/微软/支付宝等） | high |
| 域名含西里尔/希腊同形异义字符 | high |
| 可执行附件（exe/scr/js/vbs/lnk 等 21 种） | high |
| 正文链接指向裸 IP（纯文本里的 URL 与 HTML 里的 `href` 都会检查） | high |
| 链接文字显示知名品牌域名，实际指向其他域名 | high |
| 压缩包附件 | medium |
| Reply-To 与发件域不一致 | medium |
| 账户风险紧迫话术 + 外链 | medium |
| 收件服务器判定 DMARC 失败，或 SPF 失败且没有有效 DKIM（只读最上面一条 `Authentication-Results`） | medium |
| 链接文字显示的域名与实际目标不符（非品牌域名，常见于点击统计跳转） | low |

显示名中的英文品牌按整词匹配；可注册域按常见 ccTLD 二级后缀（co.uk、com.cn、ne.jp、com.tw 等）计算，不是完整的 Public Suffix List。

medium/high 风险邮件强制归入「可疑」分类并进入只读风险观察，优先级高于普通规则判定；不要求人工确认，也不自动执行破坏性动作。

## 七、审计与撤销

- `audit_log` 表记录每一个动作：时间、执行者（user/rule/ai/system）、动作、安全等级、目标数量与 id 列表、原因、**是否被拦截**、是否可撤销、撤销载荷。
- **被策略拦截的动作同样留痕**（`allowed=0`），可在安全中心看到拦截原因。
- 每次自动治理另写 `governance_runs`/`governance_decisions`，可追踪版本、六部归属、回退原因与分类前后值。
- 可撤销动作提供 `/api/audit/{id}/undo`；不可逆动作（purge）明确拒绝撤销请求，不给虚假承诺。
- 审计日志可导出为 JSON/CSV（`GET /api/audit/export`）：需要登录，默认最多 5000 条/次，只含动作元数据，不含 `target_ids` 与 `undo_payload`，原因文本中的邮箱地址会遮蔽为 `***@域名`；CSV 对公式注入字符加前导单引号。
- 日志中不写入任何凭证。

## 八、其他已实现的安全措施

- 授权码/OAuth Token 用 Fernet 加密落库，密钥由 `MAILHUB_SECRET` 经 HKDF-SHA256 派生，主密钥在 `/opt/mailhub/.env`（0600）。更换密钥时把旧值设为 `MAILHUB_SECRET_PREVIOUS` 重启一次，启动时会把所有凭据改用新密钥重新加密；解密失败会写警告日志（不含密文）
- 会话保存在服务端（只存令牌的 SHA-256）：网页端 cookie 为 `httponly` + `samesite=lax`；HTTPS（含反代 HTTPS）下强制 `secure`，只有本机/私有网段的明文 HTTP 调试才允许省略 `secure`。不信任客户端可伪造的 `X-Forwarded-Proto`，反代场景由 uvicorn 的 `--proxy-headers --forwarded-allow-ips=127.0.0.1` 把可信代理头转成请求 scheme。原生客户端使用 `Authorization: Bearer <token>` 认证。支持列出已登录设备与单独吊销；登出只吊销当前设备；修改密码或"退出所有设备"会吊销全部会话
- 除登录（`/api/login`）与健康检查（`/api/health`）外，免会话的接口只有 OAuth 回调：`GET /api/oauth/{provider}/callback` 与 `POST /api/oauth/{provider}/fragment`（`provider` 只允许 `[a-z0-9_]+`，正则整段精确匹配，方法也必须是 GET / POST，不按 `/api/oauth/` 前缀放行）。安卓 App 用系统浏览器打开授权页（不引入 Custom Tabs），那里没有 MailHub 的 cookie，所以免会话；依据是这两个端点不读 cookie 也不读 Bearer，只按 `state` 定位事务：`state` 是 32 字节随机数，库里只存 SHA-256，10 分钟过期、只能消费一次，而 `/api/oauth/start` 本身要求登录。CSRF 的 Origin 校验对这些请求不变
- 登录失败按来源 IP 指数退避：前 5 次不限，之后等待 60 秒并逐次翻倍，最长 1 小时；所有来源合计 10 分钟内失败 100 次时暂停登录
- 首次启动生成的管理密码写入数据目录下的 `initial-admin-password.txt`（0600），日志里只有文件路径；改密码后该文件被删除
- CSRF：会改变状态的 `/api` 请求必须来自本站（`Origin` 与 Host 或 `MAILHUB_PUBLIC_URL` 一致，或 `Sec-Fetch-Site: same-origin`）；跨站请求返回 403
- 所有响应带 `X-Content-Type-Options`、`X-Frame-Options: DENY`、`Referrer-Policy` 和强制 CSP：`default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; connect-src 'self'; frame-src 'self'; frame-ancestors 'none'`（前端无内联脚本/内联事件处理器；邮件正文 iframe 另有更小的 meta CSP 默认拦截外链图片；OAuth 回调页单独声明所需的最小策略）
- Onepush 推送配置（含各服务商令牌/密码）、Bark 推送地址（含设备 key）和 Telegram Bot Token 都用同一套 Fernet 密钥加密保存；设置接口只返回 Onepush 服务商名、Bark 是否已设置及其主机名、Telegram Token 是否已设置，从不返回凭据本身。旧版本留在 settings 里的明文值会在启动时自动迁移成密文并删除。推送内容只有分类、发件地址、主题前 80 字和验证码（开启验证码推送时）
- nginx：80 端口只做 301 跳转到 HTTPS，启用 HSTS；所有服务商的 OAuth 回调不写访问日志
- 邮件 HTML 在**全沙箱 iframe**（`sandbox=""`，禁脚本/表单/弹窗/同源）中渲染
- **外部图片默认拦截**：CSP `img-src data:`，阻断追踪像素泄露阅读时间与 IP；用户可单封放行
- `referrerpolicy="no-referrer"`
- 附件永不自动下载或打开，仅读取文件名做静态风险判定
- 服务仅监听 `127.0.0.1:8018`，外部经 nginx TLS 访问
- systemd 加固：`NoNewPrivileges` `PrivateTmp` `ProtectSystem=strict` `MemoryMax=512M`（见 `deploy/mailhub.service`）

### 安卓客户端

- **令牌存储**：会话令牌用 Android Keystore 里不可导出的 AES-GCM 密钥加密后存进 DataStore；`allowBackup=false`，云备份与换机迁移规则排除全部本地数据
- **令牌只发给登录的那台服务器**：拦截器只给同源请求加 `Authorization` 头；切换服务器后，旧客户端收到的 401 一律忽略，不会清掉新会话
- **网络**：正式版只允许 HTTPS，信任系统 CA；debug 版只对 `10.0.2.2`、`127.0.0.1`、`localhost` 放行明文，便于本机联调
- **改密码 / 退出其他所有设备**：后端吊销全部会话后给本机签发新令牌，App 原地换上；同一时刻在途的旧令牌请求收到 401 时，不会把本机踢下线
- **连接服务器模式下 App 不接收任何凭据**：AI Key、推送地址与令牌、Onepush 配置、OAuth 客户端在 App 里只显示「已配置 / 未配置」，只能在网页端修改；App 能改的只有管理密码。本机模式的情况见下一节
- **邮箱 OAuth**：用系统浏览器打开授权页，通过 `mailhub://oauth/done?tx=<事务 id>` 返回；App 只接受与当前等待中事务相同的 id，其他值直接丢弃，深链里没有任何令牌
- **正文 WebView**：
  - 关闭脚本、文件访问和 content 访问，默认拦截全部网络加载；
  - 用户单封放行外部图片后，只放行 https 的 GET 请求；
  - 点击链接先弹确认面板并显示完整域名；
  - 风险邮件禁用链接，也不显示验证码大字块
- **发件人显示**：风险邮件，或显示名里嵌着另一个地址时，收件箱列表和后台通知显示真实地址；总览页、详情页主行与安全中心的风险观察一律显示真实地址；验证码看板：有风险的条目显示真实地址并标注，不作为最新验证码显示
- **验证码复制**：API 33 起把剪贴板内容标为敏感，60 秒后清空
- **后台通知**：
  - JobScheduler 每 15 分钟拉一次 `/api/changes`；
  - 通知一律 `VISIBILITY_PRIVATE`，锁屏只显示「收到新验证码」这类公开版本，不显示发件人、主题和验证码；
  - 后台任务不写日志；收到 401 时不改动会话

### RFC 8058 一键退订

- 仅对同时含有效 `List-Unsubscribe` HTTPS 目标与 `List-Unsubscribe-Post: List-Unsubscribe=One-Click` 的低风险邮件开放一键退订。只接受 ASCII 主机名（原始 `xn--` punycode 可用，不做 IDNA 转换）；非 ASCII 主机只允许作为只读外部链接展示。拒绝 IP 字面量、非 HTTPS、userinfo 和非 443 端口。
- 请求前只解析一次 DNS，并拒绝任何非公网 IPv4/IPv6 记录；包括 IPv4 映射 IPv6。使用已校验 IP 直连，不经系统或环境代理；TLS 使用域名 SNI 并核对证书 SAN，握手和主机校验通过后才发送固定 RFC 8058 POST。拒绝重定向，不跟随 `3xx`。
- 传输边界：只允许 TLSv1.2/1.3；连接超时 5 秒、整次请求总时限 10 秒（超时返回 504，上游失败返回 502）；请求体固定为 26 字节 `List-Unsubscribe=One-Click` 并带 `Connection: close`；只解析响应状态行，最多读取 4KB。
- 频率与幂等：必须单封二次确认（未确认返回 409 `code=confirm_required`）；同一封邮件并发请求返回 409 `code=in_progress`；已退订的邮件幂等返回 `already_unsubscribed`；全局每 60 秒最多 10 次，单封失败后冷却 10 秒，超限返回 429 并带 `Retry-After`。
- 隐私：请求会让对方服务器看到发起方的公网 IP（连接服务器模式为 MailHub 服务器，本机模式为手机），并确认该邮箱收到过这封邮件；确认弹窗会写明这一点。
- 退订 URL 的路径和查询串可能带识别令牌，只用于完成该请求；应用日志、审计、异常与 HTTP 错误响应不记录或回显这些部分，错误信息最多包含 ASCII 主机名。
- 高/中风险与「可疑」邮件不提供自动退订入口。`https_link` 仅由用户在外部浏览器打开，`mailto` 和迁移前的存量退订头为只读提示。
- **代理取舍**：自动退订刻意绕过 HTTP/SOCKS 代理，以免代理侧 DNS 解析绕过本机 SSRF 检查。只允许经代理上网的网络会导致自动退订超时或失败；详情页的一键退订区同时保留「在外部浏览器打开」入口，用户可改由浏览器自行完成退订。该限制适用于 Python 服务端与 Android 本机 `:core`。

### 安卓本机模式

本机模式下 App 不连接 MailHub 服务器，收信、规则和治理都在手机上运行。上一节的内容仍然适用，下面只列不同的地方。

**信任边界变了，风险也跟着变了：**

- **凭据在手机上**：邮箱授权码用 Android Keystore 里不可导出的 AES-GCM 密钥加密后存进本机数据库，这把密钥和会话令牌的不是同一把；`allowBackup=false` 不变。但没有服务端吊销兜底：手机丢失或被 root 后，凭据的保护只剩 Keystore 和系统沙箱。建议给 MailHub 单独生成一个授权码，手机丢失时到邮箱服务商那里吊销
- **邮件内容明文落盘**：`messages` 表（正文、发件人、验证码）在应用沙箱里是明文，没有整库加密。设备被 root 或做物理镜像后可以直接读取
- **没有应用锁，退出也不是锁定**：拿到已解锁手机的人，点「本机独立使用」就能看到全部邮件和验证码。退出本机模式只清会话，不删本机数据

**已经做的防护：**

- **连接邮箱只用 IMAPS**（993 端口隐式 TLS），不支持明文 IMAP，也不放行自签名证书。邮件库用原始 socket，不受 `network_security_config.xml` 约束，所以在代码里强制
- **主机名自己校验**：`mail.imaps.ssl.checkserveridentity` 实际设置的是 `LDAPS` 端点算法，Android 的 TLS 实现只认 `HTTPS`，单靠它在手机上不校验主机名。所以另外注入 `StrictHostnameVerifier`：只看证书的 SAN，不回退到 CN，通配符只匹配最左边一整段，任何异常都判失败
- **不监听端口**：所有 `/api/*` 请求由 `LocalApi` 在进程内回答，保留域名 `local.mailhub.invalid` 永远不出网，「连接服务器」表单也拒绝填写 `.invalid` 域名
- **破坏性操作的语义与服务器一致**：受保护邮件的 403 与二次确认、IMAP 成功后才改本地状态、审计与撤销都相同。另外多一条：邮箱重建过（UIDVALIDITY 变化）而本地还没同步时，拒绝对服务器执行写操作，避免旧 UID 指向别的邮件
- **历史邮件不通知**：账户首次同步导入的最近 30 天邮件不会弹通知
- **请求校验失败时不回显凭据**：服务器的 422 响应会带上请求体，本机模式去掉 `secret`、`password` 以及名字含 `key`、`token` 的字段

**已知限制：**

- 分类规则和治理是 Python 版的 Kotlin 移植，靠金标语料逐条对齐。AI 判定在 P0 不可用
- 只支持授权码 / 密码类账户，OAuth 账户（Outlook 等）暂不可用
- 恶意的 IMAP 服务器可以用超大响应耗尽内存：单轮最多处理 500 个 UID，但单个响应没有字节上限。邮箱服务器是用户自己配置的，这一项目前接受

## 九、明确未实现的项目

以下能力**没有实现**，不要假设它们存在：

| 项目 | 状态 | 说明 |
|---|---|---|
| 多用户与 userId 隔离 | ❌ 未实现 | 单管理员设计，所有数据属同一人；无 userId 列，**不适合多租户部署** |
| CSRF Token | ⚠️ 部分 | 用 Origin / Sec-Fetch-Site 校验代替独立 token（见第八节） |
| Gmail API / Microsoft Graph 原生 Connector | ⚠️ 框架就绪 | `connectors.py` 已提供可扩展连接器抽象与注册表；默认实现为 IMAP，尚未内置 Graph/Gmail REST API |
| IMAP IDLE 实时推送 | ❌ 未实现 | 使用轮询 + 查询驱动的突发同步 |
| 规则模拟器 | ✅ 已实现 | 支持关键词/正则模式只读预览命中数量与样例（`/api/rules/preview`），可一键应用到现有本地邮件（不覆写中高风险邮件） |
| 可视化规则编辑器 / 嵌套条件 DSL | ⚠️ 部分 | 仅支持单条件（字段 + 正则 + 分类），无 any/all 嵌套 |
| 退订管理 | ✅ 已实现 | RFC 8058 一键退订与只读外部链接提示；安全边界和代理取舍见上文 |
| 账单金额/截止日期结构化提取 | ❌ 未实现 | 仅分类为「账单」，未提取金额、商家、到期日，无提醒生成 |
| 待办/提醒系统 | ❌ 未实现 | 策略表里有 `remind` 动作定义，但无提醒存储与触达 |
| 分类完整度 | ⚠️ 部分 | 实现 8 类，规格要求的 17 类中缺「等待回复/支付交易/快递行程/社交/系统告警/垃圾邮件」等 |
| 死信队列 / 指数退避 | ⚠️ 部分 | AI 临时失败有指数退避重试；邮箱连接器内置瞬时网络重试，单账户连续同步失败自动退避（2 分钟起翻倍至 1 小时，手动同步可立即清除）；无正式 DLQ |
| 数据导出 | ✅ 已实现 | 审计日志可导出 JSON/CSV（脱敏、需登录）；完整数据库可用 SQLite 在线热备（`POST /api/backup/database`，备份内凭据仍为密文，会话与 OAuth 临时事务已清空） |
| 定时数据库备份 | ⚠️ 部分 | 已提供登录鉴权的按需热备接口，但仓库内没有定时任务；可按 DEPLOY_OAUTH.md 第 7 节用 `sqlite3 .backup` 或调用该接口自行配置定时任务，数据库须与 `MAILHUB_SECRET` 成对备份 |
| 密钥轮换 | ✅ 已实现 | 设置 `MAILHUB_SECRET_PREVIOUS` 为旧值后重启，凭据自动改用新密钥加密；之后可移除该变量 |
| 安卓证书固定（pinning） | ❌ 未实现 | 信任系统 CA。自部署服务器的证书经常更换（例如 Let's Encrypt 自动续期），固定证书容易把自己锁在外面 |
| 安卓 root / 调试器检测 | ❌ 未实现 | 设备被 root 后，Keystore 和应用沙箱都不再可信；本项目不做对抗。连接服务器模式的令牌风险靠服务端吊销兜底，本机模式没有这层兜底 |
| 本机模式应用锁 | ❌ 未实现 | 计划在 P1 用生物识别或设备凭据 |
| 本机模式整库加密 | ❌ 未实现 | 邮件内容在应用沙箱里是明文，是否加密在 P1 评估 |
| 本机模式 OAuth | ❌ 未实现 | 计划在 P2 支持 Outlook（设备码 / PKCE），P3 支持 Gmail |

## 十、测试

```bash
cd /opt/mailhub
MAILHUB_SECRET=test venv/bin/python -m pytest tests/ -q
```

GitHub Actions 在每次推送和 PR 时运行全部测试（`.github/workflows/ci.yml`）。覆盖提示词注入（8 载荷）、AI 自动降级、门下省护栏与 AI 判定范围、三省六部路由、中风险/注入自动标记、治理幂等与脱敏审计、裁决后推送、策略分级、受保护分类、清理白名单、安全扫描、规则引擎与分类基准语料、Message-ID 去重、软删除与邮件解析，以及受保护邮件的确认顺序、服务器动作的线程连接、IMAP 只清除自己的邮件、UIDVALIDITY 重建与同步水位。

测试全部使用合成邮件 fixture，仓库内无任何真实邮件或凭证。新增测试还覆盖强制 CSP 响应头、SQLite 热备的会话清理与完整性、审计导出的邮箱打码/字段裁剪/CSV 公式注入防护，以及自定义规则正则的 ReDoS 拒绝。

## 邮箱 OAuth 登录

- Microsoft 与 Google 网页登录采用授权码 + PKCE S256，并校验随机 `state`。
- 回调免会话：只有 `GET /api/oauth/{provider}/callback` 与 `POST /api/oauth/{provider}/fragment` 两条路径（`provider` 只允许 `[a-z0-9_]+`，整段精确匹配，方法也必须是 GET / POST，不按 `/api/oauth/` 前缀放行）。依据是这两个端点不读 cookie 也不读 Bearer，只按 `/api/oauth/start` 生成的 `state` 定位事务：`state` 是 32 字节随机数，库里只存 SHA-256，10 分钟过期、只能消费一次，而 `start` 本身要求登录；CSRF 的 Origin 校验不变。安卓 App 用系统浏览器打开授权页时没有 MailHub 的 cookie，需要这条通道（另见第八节）。
- 临时 OAuth 事务十分钟过期且只能消费一次：回调把事务原子地从 `pending` 更新为 `consumed`（`rowcount` 为 0 即视为"登录状态无效或已使用"），同一 `state` 的重放回调只会失败、不会覆盖第一次的结果。
- 事务不再取出即删，而是保留到 `expires_ts` 过期后由清理逻辑删除：回调完成时写入 `status=done` 与账户 id，失败时写入 `status=failed` 与截断后的错误信息；结果写失败不影响返回给浏览器的页面。
- 设备码仅加密保存在服务器。
- access token 与 refresh token 使用 `MAILHUB_SECRET` 经 HKDF 派生的 Fernet 密钥加密。
- OAuth 成功后必须先通过 IMAP XOAUTH2 打开目标账户的 `INBOX`，通过后才写入数据库。
- 同一账户的令牌刷新使用进程内互斥锁串行执行；刷新失效会标记为需要重新登录。
- App 用 `GET /api/oauth/transactions/{tx_id}`（需要登录，Bearer）轮询登录结果，响应只有 `id`、`provider`、`status`（`pending`/`consumed`/`done`/`failed`/`expired`）、`account_id`、`message`、`expires_ts`；不返回令牌、verifier、state、client_id 等任何凭据。
- 安卓客户端（`client=android`）的回调页与网易 fragment 页额外显示 `mailhub://oauth/done?tx=<事务 id>` 链接（文字为"返回 MailHub"），事务 id 经 URL 编码和 HTML 转义；链接里只有事务 id，没有任何令牌。网页弹窗的 `window.opener.postMessage` 行为不变。
- QQ、网易等未提供通用第三方 IMAP OAuth 的服务商仍要求其官方授权码，系统不会保存或尝试普通账户密码绕过限制。

部署与服务商客户端配置见 `OAUTH_SETUP.md`。
