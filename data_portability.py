"""数据备份与脱敏导出：SQLite 在线热备 + 审计日志 JSON/CSV 导出。

设计边界（与 SECURITY.md 一致）：

- 热备使用 ``sqlite3.Connection.backup``，在 WAL 模式下也能拿到一致快照；
- 备份文件中不包含 ``MAILHUB_SECRET``（它只存在于 .env），邮箱授权码和 OAuth
  令牌仍是服务端加密后的密文；会话表与 OAuth 临时事务表在备份里被清空，
  避免把哈希后的会话凭证或临时设备码带出服务器；
- 审计导出不包含 ``target_ids`` 与 ``undo_payload``，原因文本里的邮箱地址
  会遮蔽为 ``***@域名``；
- CSV 单元格做公式注入防护（以 = + - @ 开头的文本前加单引号）。
"""
from __future__ import annotations

import csv
import io
import re
import sqlite3
import time
from datetime import datetime

import db

AUDIT_EXPORT_FIELDS = (
    "id", "ts", "iso_time", "actor", "action", "tier", "target_count",
    "reason", "allowed", "reversible", "undone",
)

_EMAIL_RE = re.compile(r"(?<![\w.+-])([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def mask_sensitive_text(value: str) -> str:
    """遮蔽文本中的邮箱地址；其他内容保持原样（审计原因里不应有凭据）。"""
    text = "" if value is None else str(value)
    return _EMAIL_RE.sub(lambda m: f"***@{m.group(2)}", text)


def _iso_time(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def build_audit_export(rows) -> list[dict]:
    """把 audit_log 查询结果变成可导出的脱敏行；字段顺序固定。"""
    items = []
    for row in rows:
        r = dict(row)
        items.append({
            "id": int(r.get("id") or 0),
            "ts": float(r.get("ts") or 0),
            "iso_time": _iso_time(r.get("ts") or 0),
            "actor": str(r.get("actor") or ""),
            "action": str(r.get("action") or ""),
            "tier": str(r.get("tier") or ""),
            "target_count": int(r.get("target_count") or 0),
            "reason": mask_sensitive_text(r.get("reason") or ""),
            "allowed": int(bool(r.get("allowed"))),
            "reversible": int(bool(r.get("reversible"))),
            "undone": int(bool(r.get("undone"))),
        })
    return items


def _csv_cell(value) -> str:
    """Excel 公式注入防护：文本以 = + - @（或制表/回车）开头时加单引号。"""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def audit_export_csv(items: list[dict]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(AUDIT_EXPORT_FIELDS)
    for item in items:
        writer.writerow([_csv_cell(item.get(k, "")) for k in AUDIT_EXPORT_FIELDS])
    # UTF-8 BOM，避免 Windows Excel 把中文显示成乱码
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def create_sqlite_backup(dest_path: str) -> dict:
    """用 SQLite 在线备份 API 生成一致快照，返回 {bytes, integrity}。

    在独立线程/独立连接中调用；目标文件由调用方创建临时目录保管。
    """
    import os

    source_path = os.path.abspath(db.DB_PATH)
    if not os.path.isfile(source_path):
        raise FileNotFoundError("数据库文件不存在")
    src = sqlite3.connect(source_path, timeout=30)
    try:
        src.execute("PRAGMA busy_timeout=30000")
        dest = sqlite3.connect(dest_path, timeout=30)
        try:
            src.backup(dest)
            # 临时会话与 OAuth 事务不进入备份：恢复后应重新登录，而不是复活旧会话。
            for table in ("sessions", "oauth_transactions"):
                try:
                    dest.execute(f"DELETE FROM {table}")
                except sqlite3.OperationalError:
                    pass
            dest.commit()
            check = dest.execute("PRAGMA quick_check").fetchone()
            integrity = str(check[0]) if check else "unknown"
            if integrity != "ok":
                raise RuntimeError(f"备份完整性检查失败：{integrity}")
            dest.execute("PRAGMA journal_mode=DELETE")
            dest.commit()
        finally:
            dest.close()
    finally:
        src.close()
    size = 0
    try:
        size = os.path.getsize(dest_path)
    except OSError:
        pass
    return {"bytes": size, "integrity": integrity, "created_ts": time.time()}
