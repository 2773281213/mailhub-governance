"""SQLite 数据层：线程本地连接、建表、settings 读写"""
import logging
import os
import sqlite3
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("MAILHUB_DB", os.path.join(BASE_DIR, "data", "mailhub.db"))

log = logging.getLogger("mailhub.db")

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(
  k TEXT PRIMARY KEY,
  v TEXT
);

CREATE TABLE IF NOT EXISTS accounts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  provider TEXT NOT NULL,
  email TEXT NOT NULL,
  imap_host TEXT NOT NULL,
  imap_port INTEGER NOT NULL DEFAULT 993,
  auth_type TEXT NOT NULL DEFAULT 'password',
  secret_enc TEXT DEFAULT '',
  oauth_refresh_enc TEXT DEFAULT '',
  oauth_access_enc TEXT DEFAULT '',
  oauth_expires REAL DEFAULT 0,
  enabled INTEGER DEFAULT 1,
  poll_interval INTEGER DEFAULT 300,
  last_uid INTEGER DEFAULT 0,
  uidvalidity INTEGER DEFAULT 0,
  last_sync REAL DEFAULT 0,
  last_error TEXT DEFAULT '',
  color TEXT DEFAULT '#38bdf8',
  created_ts REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  uid INTEGER NOT NULL,
  msg_id TEXT DEFAULT '',
  subject TEXT DEFAULT '',
  sender_name TEXT DEFAULT '',
  sender_addr TEXT DEFAULT '',
  date_ts REAL DEFAULT 0,
  snippet TEXT DEFAULT '',
  body_text TEXT DEFAULT '',
  body_html TEXT DEFAULT '',
  category TEXT DEFAULT '未分类',
  otp_code TEXT DEFAULT '',
  importance INTEGER DEFAULT 0,
  summary TEXT DEFAULT '',
  ai_done INTEGER DEFAULT 0,
  unread INTEGER DEFAULT 1,
  has_attach INTEGER DEFAULT 0,
  unsubscribe INTEGER DEFAULT 0,
  created_ts REAL DEFAULT 0,
  governance_version TEXT DEFAULT '',
  governance_ministry TEXT DEFAULT '',
  governance_action TEXT DEFAULT '',
  governance_source TEXT DEFAULT '',
  governance_reason TEXT DEFAULT '',
  governance_ts REAL DEFAULT 0,
  UNIQUE(account_id, uid)
);
CREATE INDEX IF NOT EXISTS idx_msg_date ON messages(date_ts DESC);
CREATE INDEX IF NOT EXISTS idx_msg_cat ON messages(category);
CREATE INDEX IF NOT EXISTS idx_msg_acc ON messages(account_id);

CREATE TABLE IF NOT EXISTS rules(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT DEFAULT '',
  field TEXT NOT NULL,
  pattern TEXT NOT NULL,
  category TEXT NOT NULL,
  priority INTEGER DEFAULT 100,
  enabled INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS digests(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT UNIQUE,
  content TEXT DEFAULT '',
  created_ts REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS aliases(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  alias TEXT UNIQUE NOT NULL,
  account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
  name TEXT DEFAULT '',
  created_ts REAL DEFAULT 0,
  last_query_ts REAL DEFAULT 0
);

-- 审计日志：每一个改变邮件状态的动作都要留痕，可撤销的附带还原载荷
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  actor TEXT NOT NULL,          -- user | rule | ai | system
  action TEXT NOT NULL,         -- soft_delete | purge | read | archive ...
  tier TEXT DEFAULT '',         -- A | B | C
  target_count INTEGER DEFAULT 0,
  target_ids TEXT DEFAULT '',   -- JSON 数组
  reason TEXT DEFAULT '',
  allowed INTEGER DEFAULT 1,    -- 0 = 被策略引擎拦截
  reversible INTEGER DEFAULT 0,
  undone INTEGER DEFAULT 0,
  undo_payload TEXT DEFAULT ''  -- JSON，撤销所需的原始状态
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts DESC);

-- 自动「三省六部」治理运行。只保存统计，不保存邮件正文或凭据。
CREATE TABLE IF NOT EXISTS governance_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  version TEXT NOT NULL,
  trigger TEXT NOT NULL DEFAULT 'system',
  status TEXT NOT NULL DEFAULT 'running',
  started_ts REAL NOT NULL,
  finished_ts REAL DEFAULT 0,
  selected_count INTEGER DEFAULT 0,
  processed_count INTEGER DEFAULT 0,
  ai_count INTEGER DEFAULT 0,
  fallback_count INTEGER DEFAULT 0,
  suspicious_count INTEGER DEFAULT 0,
  error_count INTEGER DEFAULT 0,
  ministry_counts TEXT DEFAULT '{}',
  category_counts TEXT DEFAULT '{}',
  error TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_governance_runs_ts ON governance_runs(started_ts DESC);

-- 每封邮件的自动裁决轨迹。evidence 只含布尔/枚举信号，不含原文。
CREATE TABLE IF NOT EXISTS governance_decisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES governance_runs(id) ON DELETE CASCADE,
  message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  ts REAL NOT NULL,
  version TEXT NOT NULL,
  ministry TEXT NOT NULL,
  category_before TEXT DEFAULT '',
  category_after TEXT NOT NULL,
  confidence REAL DEFAULT 0,
  source TEXT DEFAULT '',
  fallback INTEGER DEFAULT 0,
  reason TEXT DEFAULT '',
  evidence TEXT DEFAULT '{}',
  UNIQUE(run_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_governance_decisions_message
  ON governance_decisions(message_id, ts DESC);

-- 管理员会话：只保存令牌的 SHA-256，可逐个吊销
CREATE TABLE IF NOT EXISTS sessions(
  id_hash TEXT PRIMARY KEY,
  created_ts REAL NOT NULL,
  expires_ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON sessions(expires_ts);
"""

# 增量迁移：旧库补列（新库建表语句里已包含则忽略报错）
MIGRATIONS = [
    "ALTER TABLE messages ADD COLUMN to_addr TEXT DEFAULT ''",
    # 软删除：置为删除时间戳而非物理删除，回收站可恢复
    "ALTER TABLE messages ADD COLUMN deleted_ts REAL DEFAULT 0",
    # 安全扫描结果
    "ALTER TABLE messages ADD COLUMN risk_level TEXT DEFAULT 'none'",
    "ALTER TABLE messages ADD COLUMN risk_reasons TEXT DEFAULT ''",
    # AI 判定的置信度与人工复核标记
    "ALTER TABLE messages ADD COLUMN confidence REAL DEFAULT 0",
    "ALTER TABLE messages ADD COLUMN needs_review INTEGER DEFAULT 0",
    "ALTER TABLE messages ADD COLUMN ai_reason TEXT DEFAULT ''",
    # 自动三省六部治理：只写标签、摘要与审计元数据，不执行外部动作
    "ALTER TABLE messages ADD COLUMN governance_version TEXT DEFAULT ''",
    "ALTER TABLE messages ADD COLUMN governance_ministry TEXT DEFAULT ''",
    "ALTER TABLE messages ADD COLUMN governance_action TEXT DEFAULT ''",
    "ALTER TABLE messages ADD COLUMN governance_source TEXT DEFAULT ''",
    "ALTER TABLE messages ADD COLUMN governance_reason TEXT DEFAULT ''",
    "ALTER TABLE messages ADD COLUMN governance_ts REAL DEFAULT 0",
    # 供 Message-ID 去重（跨账户/转发场景）
    "CREATE INDEX IF NOT EXISTS idx_msg_msgid ON messages(msg_id)",
    "CREATE INDEX IF NOT EXISTS idx_msg_deleted ON messages(deleted_ts)",
    "CREATE INDEX IF NOT EXISTS idx_msg_governance ON messages(governance_version, deleted_ts)",
    # AI 临时失败后的自动重试（次数与下次重试时间）
    "ALTER TABLE messages ADD COLUMN ai_retry_count INTEGER DEFAULT 0",
    "ALTER TABLE messages ADD COLUMN ai_retry_ts REAL DEFAULT 0",
    # 邮件头群发信号（只含布尔值的 JSON），供规则与 AI 判定
    "ALTER TABLE messages ADD COLUMN header_signals TEXT DEFAULT '{}'",
    # 重要/安全推送在治理裁决后发出；非 0 表示已排队推送，避免重复
    "ALTER TABLE messages ADD COLUMN alert_ts REAL DEFAULT 0",
    # 账单分级：同类模板键、等级（重要/一般）、交易画像（只含枚举与金额）、用户手动锁定
    "ALTER TABLE messages ADD COLUMN template_key TEXT DEFAULT ''",
    "ALTER TABLE messages ADD COLUMN bill_tier TEXT DEFAULT ''",
    "ALTER TABLE messages ADD COLUMN bill_facets TEXT DEFAULT '{}'",
    "ALTER TABLE messages ADD COLUMN bill_tier_locked INTEGER DEFAULT 0",
    "CREATE INDEX IF NOT EXISTS idx_msg_template ON messages(template_key, date_ts)",
    # 用户对「同类账单」的分级偏好，按模板键保存
    """CREATE TABLE IF NOT EXISTS bill_prefs(
         template_key TEXT PRIMARY KEY,
         tier TEXT NOT NULL,
         created_ts REAL NOT NULL
       )""",
    "ALTER TABLE sessions ADD COLUMN label TEXT DEFAULT ''",
    "ALTER TABLE sessions ADD COLUMN client TEXT DEFAULT 'web'",
    "ALTER TABLE sessions ADD COLUMN last_seen_ts REAL DEFAULT 0",
    # 移动端游标分页与增量变更：收件箱列表按 (date_ts DESC, id DESC) 翻页
    "CREATE INDEX IF NOT EXISTS idx_msg_deleted_date ON messages(deleted_ts, date_ts DESC, id DESC)",
    # 大邮件保护：正文只存了头部和开头的 1MB 时置 1，提示用户到网页邮箱看原文
    "ALTER TABLE messages ADD COLUMN body_truncated INTEGER DEFAULT 0",
    # 已读状态双向同步的待推送标记：1 = 要在服务器上标为已读，-1 = 标为未读，0 = 无
    "ALTER TABLE messages ADD COLUMN flag_push INTEGER DEFAULT 0",
    # RFC 8058 安全一键退订：类型（one_click / https_link / mailto / ''）、目标 URI 与完成时间
    "ALTER TABLE messages ADD COLUMN unsubscribe_kind TEXT DEFAULT ''",
    "ALTER TABLE messages ADD COLUMN unsubscribe_target TEXT DEFAULT ''",
    "ALTER TABLE messages ADD COLUMN unsubscribed_ts REAL DEFAULT 0",
]

# ---------- FTS5 三元组索引（邮件搜索） ----------
# 邮箱搜索原来用 LIKE '%词%' 扫全表，前导通配符用不上索引。这里给
# subject / sender_name / sender_addr / snippet 建一张 external content 的 FTS5
# 三元组表，做任意子串匹配（中文按每 3 个字符一组，同样有效）。
# 不支持 FTS5 或 trigram 分词的 SQLite 会在建表时抛 OperationalError，
# 这时只记一条日志，搜索整体回落原来的 LIKE 路径，其余功能不受影响。
# 正文 body_text 体积大、原来的搜索也不含它，因此不索引。
# trigram 默认折叠 ASCII 大小写，与 LIKE 一致；非 ASCII 字母也会被折叠，
# 因此像 ÄRGER 这种关键词会比 LIKE 多命中（覆盖面更宽，不影响英文与中文搜索）。

# 可用性缓存在模块级变量里：None=还没探测，True/False=探测结果。
# 同时记住缓存对应的是哪个库，换库（测试、演示脚本）后重新探测。
_fts_available = None
_fts_db_path = None


def _fts_statements():
    """FTS5 表与三个同步触发器的建表语句（官方 external content 写法，可重复执行）。"""
    return [
        """CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
             subject, sender_name, sender_addr, snippet,
             content='messages', content_rowid='id', tokenize='trigram'
           )""",
        """CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
             INSERT INTO messages_fts(rowid, subject, sender_name, sender_addr, snippet)
             VALUES(new.id, new.subject, new.sender_name, new.sender_addr, new.snippet);
           END""",
        """CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
             INSERT INTO messages_fts(messages_fts, rowid, subject, sender_name, sender_addr, snippet)
             VALUES('delete', old.id, old.subject, old.sender_name, old.sender_addr, old.snippet);
           END""",
        """CREATE TRIGGER IF NOT EXISTS messages_fts_au
           AFTER UPDATE OF subject, sender_name, sender_addr, snippet ON messages BEGIN
             INSERT INTO messages_fts(messages_fts, rowid, subject, sender_name, sender_addr, snippet)
             VALUES('delete', old.id, old.subject, old.sender_name, old.sender_addr, old.snippet);
             INSERT INTO messages_fts(rowid, subject, sender_name, sender_addr, snippet)
             VALUES(new.id, new.subject, new.sender_name, new.sender_addr, new.snippet);
           END""",
    ]


def _create_fts(conn: sqlite3.Connection):
    """建 FTS5 表与触发器；第一次建表后回填已有邮件（之后启动不再重复回填）。"""
    existed = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'").fetchone()
    for sql in _fts_statements():
        conn.execute(sql)
    if not existed:
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")


def init_fts(conn: sqlite3.Connection) -> bool:
    """初始化 FTS5 索引并缓存可用性；不可用时只记日志，返回 False。"""
    global _fts_available, _fts_db_path
    if _fts_available is not None and _fts_db_path == DB_PATH:
        return _fts_available
    try:
        _create_fts(conn)
    except sqlite3.OperationalError as exc:
        log.warning("SQLite 不支持 FTS5 trigram 索引，邮件搜索回落到 LIKE：%s", exc)
        _fts_available = False
        _fts_db_path = DB_PATH
        return False
    _fts_available = True
    _fts_db_path = DB_PATH
    return True


def fts_search_available() -> bool:
    """邮件搜索能否走 FTS5 三元组索引（可用性缓存，不重复探测）。"""
    if _fts_available is None or _fts_db_path != DB_PATH:
        init_fts(get_conn())
    return bool(_fts_available)


def get_conn() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    cached_path = getattr(_local, "path", None)
    if conn is not None and cached_path != DB_PATH:
        try:
            conn.close()
        except Exception:
            pass
        conn = None
        _local.conn = None
        _local.path = None

    if conn is None:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
        _local.path = DB_PATH
    return conn


def init_db():
    conn = get_conn()
    conn.executescript(SCHEMA)
    for sql in MIGRATIONS:
        try:
            conn.execute(sql)
        except sqlite3.OperationalError as exc:
            # 只忽略预期的重复列。权限、损坏或 SQL 错误必须在启动时立即暴露，
            # 不能等到治理运行时才以“缺列”形式晚失败。
            if "duplicate column name" not in str(exc).lower():
                raise
    _pin_legacy_ai_base_url(conn)
    # 邮件搜索的三元组索引：建表/建触发器幂等，首次建表后回填
    init_fts(conn)
    conn.commit()


# 旧版本在 ai_base_url 未设置时默认使用作者自建的中转地址。新版本不再提供默认值；
# 这里只为已经在用 AI 的旧部署把原来的隐式默认值显式写入 settings，保持行为不变。
_LEGACY_AI_BASE_URL = "https://api.11451405.xyz/v1"


def _pin_legacy_ai_base_url(conn: sqlite3.Connection):
    if conn.execute("SELECT 1 FROM settings WHERE k='ai_base_url'").fetchone():
        return
    in_use = conn.execute(
        "SELECT 1 FROM settings WHERE (k='ai_enabled' AND v='1') OR (k='ai_key_enc' AND v != '')"
    ).fetchone()
    if in_use:
        conn.execute("INSERT INTO settings(k, v) VALUES('ai_base_url', ?)", (_LEGACY_AI_BASE_URL,))


def get_setting(key: str, default: str = "") -> str:
    row = get_conn().execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
    return row["v"] if row else default


def set_setting(key: str, value: str):
    conn = get_conn()
    conn.execute(
        "INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (key, str(value)),
    )
    conn.commit()


def now() -> float:
    return time.time()


def remove_external_api_settings():
    """旧版"注册机取码"外部 API 已移除：删除它留下的访问令牌和别名基座设置。

    aliases 表保留（不再写入），避免改动旧库结构。
    """
    conn = get_conn()
    conn.execute("DELETE FROM settings WHERE k IN ('ext_token', 'alias_account_id')")
    conn.commit()


# ---------- 审计 ----------

def audit(action: str, *, actor: str = "system", tier: str = "",
          target_ids=None, reason: str = "", allowed: bool = True,
          reversible: bool = False, undo_payload=None) -> int:
    """写一条审计记录，返回其 id。任何改变邮件状态的动作都应调用（含被拦截的）。"""
    import json as _json
    ids = list(target_ids or [])
    conn = get_conn()
    cur = conn.execute(
        """INSERT INTO audit_log(ts, actor, action, tier, target_count, target_ids,
                                 reason, allowed, reversible, undone, undo_payload)
           VALUES(?,?,?,?,?,?,?,?,?,0,?)""",
        (time.time(), actor, action, tier, len(ids), _json.dumps(ids[:2000]),
         reason[:500], int(allowed), int(reversible),
         _json.dumps(undo_payload) if undo_payload is not None else ""),
    )
    conn.commit()
    return cur.lastrowid
