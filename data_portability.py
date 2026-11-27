"""数据备份与脱敏导出：SQLite 在线热备、审计日志 JSON/CSV 导出与可选口令加密容器（MHBAK1）。

设计边界（与 SECURITY.md 一致）：

- 热备使用 ``sqlite3.Connection.backup``，在 WAL 模式下也能拿到一致快照；
- 备份文件中不包含 ``MAILHUB_SECRET``（它只存在于 .env），邮箱授权码和 OAuth
  令牌默认保留服务端加密密文；若传 ``include_credentials=False``，会在热备副本中清空
  全部账户凭据与加密设置项并执行 ``VACUUM`` 擦除空闲页残留；
- 会话表与 OAuth 临时事务表在备份里被清空，避免把哈希后的会话凭证或临时设备码带出服务器；
- 可选口令加密采用带版本头的 ``MHBAK1`` 容器：``PBKDF2-HMAC-SHA256`` 派生 256 位密钥，
  ``AES-256-GCM`` 认证加密，文件头作为 AAD 一并受认证保护；服务端不保存口令；
- 审计导出不包含 ``target_ids`` 与 ``undo_payload``，原因文本里的邮箱地址
  会遮蔽为 ``***@域名``；
- CSV 单元格做公式注入防护（以 = + - @ 开头的文本前加单引号）。
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import struct
import time
from datetime import datetime

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import db

AUDIT_EXPORT_FIELDS = (
    "id", "ts", "iso_time", "actor", "action", "tier", "target_count",
    "reason", "allowed", "reversible", "undone",
)

CONTAINER_MAGIC_PREFIX = b"MHBAK1\x00"
CONTAINER_VERSION = 1
CONTAINER_MAGIC = CONTAINER_MAGIC_PREFIX + bytes([CONTAINER_VERSION])
MAX_HEADER_BYTES = 64 * 1024
DEFAULT_KDF_ITERATIONS = 600_000
MIN_KDF_ITERATIONS = 10_000
MAX_KDF_ITERATIONS = 10_000_000
MIN_PASSPHRASE_LEN = 8
MAX_PASSPHRASE_LEN = 512
SALT_BYTES = 16
NONCE_BYTES = 12
GCM_TAG_BYTES = 16

_EMAIL_RE = re.compile(r"(?<![\w.+-])([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")


class BackupDecryptionError(ValueError):
    """解密或校验加密备份容器失败时抛出的可读异常。"""


def validate_passphrase(passphrase: str) -> str:
    """校验备份加密口令：不允许空值、NUL 字符或过短口令。"""
    if not isinstance(passphrase, str) or not passphrase:
        raise ValueError(f"加密口令至少需要 {MIN_PASSPHRASE_LEN} 个字符")
    if "\x00" in passphrase:
        raise ValueError("加密口令不能包含空字节")
    if len(passphrase) < MIN_PASSPHRASE_LEN:
        raise ValueError(f"加密口令至少需要 {MIN_PASSPHRASE_LEN} 个字符")
    if len(passphrase) > MAX_PASSPHRASE_LEN:
        raise ValueError(f"加密口令长度不能超过 {MAX_PASSPHRASE_LEN} 个字符")
    return passphrase


def encrypt_container(
    plaintext: bytes,
    passphrase: str,
    *,
    fmt: str,
    filename: str = "",
    include_credentials: bool = True,
    iterations: int = DEFAULT_KDF_ITERATIONS,
) -> bytes:
    """将字节载荷封装为带版本与 KDF 参数头的 MHBAK1 (AES-256-GCM) 加密容器。"""
    pwd = validate_passphrase(passphrase)
    if iterations < MIN_KDF_ITERATIONS or iterations > MAX_KDF_ITERATIONS:
        raise ValueError("KDF 迭代次数超出允许范围")
    salt = secrets.token_bytes(SALT_BYTES)
    nonce = secrets.token_bytes(NONCE_BYTES)
    key = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), salt, int(iterations), dklen=32)
    header_obj = {
        "v": CONTAINER_VERSION,
        "kdf": "pbkdf2-hmac-sha256",
        "iter": int(iterations),
        "salt": base64.b64encode(salt).decode("ascii"),
        "alg": "aes-256-gcm",
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "format": str(fmt or "bin"),
        "filename": str(filename or ""),
        "include_credentials": bool(include_credentials),
        "created_ts": round(time.time(), 3),
    }
    header_bytes = json.dumps(header_obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    prefix = CONTAINER_MAGIC + struct.pack(">I", len(header_bytes)) + header_bytes
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, prefix)
    return prefix + ciphertext


def decrypt_container(blob: bytes, passphrase: str) -> tuple[bytes, dict]:
    """校验并解密 MHBAK1 容器，返回 (明文字节, 头部元数据 dict)。"""
    if not isinstance(passphrase, str) or not passphrase:
        raise BackupDecryptionError("请提供解密口令")
    if not isinstance(blob, (bytes, bytearray)) or len(blob) < len(CONTAINER_MAGIC) + 4:
        raise BackupDecryptionError("不是有效的 MailHub 加密备份文件（文件过短或已被截断）")
    raw = bytes(blob)
    if not raw.startswith(CONTAINER_MAGIC_PREFIX):
        raise BackupDecryptionError("不是有效的 MailHub 加密备份文件（缺少 MHBAK1 文件头）")
    version = raw[len(CONTAINER_MAGIC_PREFIX)]
    if version != CONTAINER_VERSION:
        raise BackupDecryptionError(f"不支持的加密容器版本：v{version}，请升级解密工具")
    header_len = struct.unpack(">I", raw[8:12])[0]
    if header_len <= 0 or header_len > MAX_HEADER_BYTES:
        raise BackupDecryptionError("加密备份文件头已损坏（头部长度异常）")
    header_end = 12 + header_len
    if len(raw) < header_end + GCM_TAG_BYTES:
        raise BackupDecryptionError("加密备份文件不完整或已被截断")
    header_bytes = raw[12:header_end]
    ciphertext = raw[header_end:]
    try:
        header = json.loads(header_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupDecryptionError("加密备份文件头已损坏（无法解析 JSON 元数据）") from exc
    if not isinstance(header, dict):
        raise BackupDecryptionError("加密备份文件头格式无效")
    if header.get("kdf") != "pbkdf2-hmac-sha256" or header.get("alg") != "aes-256-gcm":
        raise BackupDecryptionError("不支持的加密算法或密钥派生参数")
    try:
        iterations = int(header["iter"])
        salt = base64.b64decode(str(header["salt"]), validate=True)
        nonce = base64.b64decode(str(header["nonce"]), validate=True)
    except Exception as exc:
        raise BackupDecryptionError("加密备份文件头中的密钥参数已损坏") from exc
    if (
        iterations < MIN_KDF_ITERATIONS
        or iterations > MAX_KDF_ITERATIONS
        or len(salt) != SALT_BYTES
        or len(nonce) != NONCE_BYTES
    ):
        raise BackupDecryptionError("加密备份文件头中的安全参数不合法")
    key = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, iterations, dklen=32)
    aad = raw[:header_end]
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise BackupDecryptionError(
            "解密失败：口令错误，或备份文件内容已被篡改（GCM 认证校验未通过）"
        ) from exc
    return plaintext, header


def encrypt_file(
    src_path: str,
    dest_path: str,
    passphrase: str,
    *,
    fmt: str,
    filename: str = "",
    include_credentials: bool = True,
    iterations: int = DEFAULT_KDF_ITERATIONS,
) -> int:
    """读取本地临时备份文件并写成 MHBAK1 加密文件，返回密文字节数。"""
    with open(src_path, "rb") as fh:
        plain = fh.read()
    encrypted = encrypt_container(
        plain,
        passphrase,
        fmt=fmt,
        filename=filename,
        include_credentials=include_credentials,
        iterations=iterations,
    )
    with open(dest_path, "wb") as fh:
        fh.write(encrypted)
    return len(encrypted)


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


def _scrub_backup_credentials(dest: sqlite3.Connection) -> None:
    """在备份副本中清空邮箱凭据、推送密钥与 AI/OAuth 客户端密钥，并紧缩空闲页。"""
    try:
        dest.execute(
            """UPDATE accounts
               SET secret_enc='', oauth_refresh_enc='', oauth_access_enc='', oauth_expires=0"""
        )
    except sqlite3.OperationalError:
        pass
    try:
        dest.execute(
            """DELETE FROM settings
               WHERE k LIKE '%\\_enc' ESCAPE '\\'
                  OR k IN ('notify_bark_url', 'notify_tg_token')"""
        )
    except sqlite3.OperationalError:
        pass


def create_sqlite_backup(dest_path: str, *, include_credentials: bool = True) -> dict:
    """用 SQLite 在线备份 API 生成一致快照，返回 {bytes, integrity, include_credentials}。

    在独立线程/独立连接中调用；目标文件由调用方创建临时目录保管。
    """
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
            if not include_credentials:
                _scrub_backup_credentials(dest)
            dest.commit()
            dest.execute("PRAGMA journal_mode=DELETE")
            dest.commit()
            if not include_credentials:
                # VACUUM 重写全部数据页，彻底清除被清空密文在 SQLite 空闲页中的字节残留
                dest.execute("VACUUM")
            check = dest.execute("PRAGMA quick_check").fetchone()
            integrity = str(check[0]) if check else "unknown"
            if integrity != "ok":
                raise RuntimeError(f"备份完整性检查失败：{integrity}")
        finally:
            dest.close()
    finally:
        src.close()
    size = 0
    try:
        size = os.path.getsize(dest_path)
    except OSError:
        pass
    return {
        "bytes": size,
        "integrity": integrity,
        "include_credentials": bool(include_credentials),
        "created_ts": time.time(),
    }
