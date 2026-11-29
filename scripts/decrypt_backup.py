#!/usr/bin/env python3
"""离线解密 MailHub 加密备份或审计导出文件（MHBAK1 容器）。

用法示例：
  python scripts/decrypt_backup.py -i mailhub-backup-20261127.sqlite3.enc -o restored.sqlite3
  MAILHUB_BACKUP_PASSPHRASE="..." python scripts/decrypt_backup.py -i audit.json.enc -o audit.json
"""
from __future__ import annotations

import argparse
import getpass
import os
import sqlite3
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# data_portability 仅在创建热备时读取 db.DB_PATH，离线解密不依赖运行期数据库
os.environ.setdefault("MAILHUB_SECRET", "offline-decrypt-placeholder-not-used-for-fernet")

import data_portability  # noqa: E402


def _resolve_passphrase(args: argparse.Namespace) -> str:
    if args.passphrase:
        return args.passphrase
    if args.passphrase_env:
        val = os.environ.get(args.passphrase_env, "")
        if val:
            return val
        raise data_portability.BackupDecryptionError(
            f"环境变量 {args.passphrase_env} 未设置或为空"
        )
    env_default = os.environ.get("MAILHUB_BACKUP_PASSPHRASE", "")
    if env_default:
        return env_default
    if sys.stdin.isatty():
        return getpass.getpass("请输入备份解密口令: ")
    raise data_portability.BackupDecryptionError(
        "未提供解密口令（可通过 --passphrase、--passphrase-env 或环境变量 MAILHUB_BACKUP_PASSPHRASE 传入）"
    )


def _verify_sqlite_file(path: str) -> None:
    conn = sqlite3.connect(path)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        verdict = str(row[0]) if row else "unknown"
        if verdict != "ok":
            raise data_portability.BackupDecryptionError(
                f"解密后的 SQLite 数据库完整性校验未通过：{verdict}"
            )
    except sqlite3.DatabaseError as exc:
        raise data_portability.BackupDecryptionError(
            f"解密结果不是有效的 SQLite 数据库文件：{exc}"
        ) from exc
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="解密 MailHub 加密热备与审计导出文件（MHBAK1）")
    parser.add_argument("-i", "--input", required=True, help="输入的 .enc 加密文件路径")
    parser.add_argument("-o", "--output", default="", help="解密后的输出路径（默认去掉末尾 .enc）")
    parser.add_argument("--passphrase", default="", help="解密口令（交互终端推荐留空按提示输入）")
    parser.add_argument(
        "--passphrase-env",
        default="",
        help="从指定环境变量读取解密口令（默认优先检查 MAILHUB_BACKUP_PASSPHRASE）",
    )
    args = parser.parse_args(argv)

    in_path = os.path.abspath(args.input)
    if not os.path.isfile(in_path):
        print(f"错误：找不到输入文件 {in_path}", file=sys.stderr)
        return 1

    out_path = args.output.strip()
    if not out_path:
        out_path = in_path[:-4] if in_path.lower().endswith(".enc") else (in_path + ".decrypted")
    out_path = os.path.abspath(out_path)
    if os.path.abspath(out_path) == in_path:
        print("错误：输出路径不能与输入加密文件相同", file=sys.stderr)
        return 1

    try:
        passphrase = _resolve_passphrase(args)
        with open(in_path, "rb") as fh:
            blob = fh.read()
        plaintext, header = data_portability.decrypt_container(blob, passphrase)
    except data_portability.BackupDecryptionError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"读取加密文件失败：{exc}", file=sys.stderr)
        return 1

    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = out_path + ".part"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(plaintext)
        if header.get("format") == "sqlite3":
            _verify_sqlite_file(tmp_path)
        os.replace(tmp_path, out_path)
    except data_portability.BackupDecryptionError as exc:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        print(f"写入输出文件失败：{exc}", file=sys.stderr)
        return 1

    fmt = header.get("format") or "unknown"
    cred_note = ""
    if fmt == "sqlite3":
        cred_note = "（含加密凭据）" if header.get("include_credentials", True) else "（已剔除凭据）"
    print(f"解密成功：{out_path}（格式={fmt}{cred_note}，{len(plaintext)} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
