"""测试 R7：数据库热备与审计导出加密（MHBAK1 容器、凭据剔除、篡改/截断/口令错误校验与向后兼容）。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

import app as mailhub_app
import data_portability
import db
import oauth_auth
from security import encrypt, hash_password


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "mailhub.db"))
    db.init_db()
    oauth_auth.init_oauth_db()
    yield


def _authed_client() -> TestClient:
    db.set_setting("admin_hash", hash_password("TestAdmin#2026"))
    client = TestClient(mailhub_app.app, base_url="https://testserver")
    resp = client.post("/api/login", json={"password": "TestAdmin#2026"})
    assert resp.status_code == 200
    return client


def _seed_account_and_secrets() -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM messages")
    conn.execute("DELETE FROM accounts")
    conn.execute(
        """INSERT INTO accounts(id, name, provider, email, imap_host, imap_port,
                                auth_type, secret_enc, oauth_refresh_enc, enabled)
           VALUES(1, '主力邮箱', 'qq', 'owner@qq.com', 'imap.qq.com', 993,
                  'password', ?, ?, 1)""",
        (encrypt("super-secret-imap-code"), encrypt("super-secret-refresh-token")),
    )
    conn.execute(
        """INSERT INTO messages(id, account_id, uid, msg_id, subject, sender_addr,
                                date_ts, category, unread, deleted_ts)
           VALUES(10, 1, 101, '<enc10@example>', '年度对账单', 'fin@corp.example',
                  1790000000.0, '账单', 1, 0)""",
    )
    conn.commit()
    db.set_setting("ai_key_enc", encrypt("sk-secret-ai-key"))
    db.set_setting("notify_tg_token_enc", encrypt("12345:tg-secret"))
    db.audit("read", actor="user", tier="A", target_ids=[10], reason="测试审计 owner@qq.com")


def test_unencrypted_backup_and_audit_export_remain_backward_compatible(monkeypatch):
    monkeypatch.setattr(data_portability, "DEFAULT_KDF_ITERATIONS", 12_000)
    _seed_account_and_secrets()
    client = _authed_client()

    # 无请求体的旧版调用返回未加密 .sqlite3
    resp = client.post("/api/backup/database")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/vnd.sqlite3")
    assert resp.content.startswith(b"SQLite format 3\x00")

    # 旧版 GET /api/audit/export 保持原样
    j_resp = client.get("/api/audit/export?format=json&limit=50")
    assert j_resp.status_code == 200
    parsed = json.loads(j_resp.content.decode("utf-8"))
    assert parsed["format"] == "json"
    assert any("***@qq.com" in item["reason"] for item in parsed["items"])

    c_resp = client.get("/api/audit/export?format=csv&limit=50")
    assert c_resp.status_code == 200
    assert c_resp.content.startswith(b"\xef\xbb\xbfid,ts,iso_time")


def test_encrypted_backup_and_cli_decrypt_roundtrip_and_passphrase_never_logged(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(data_portability, "DEFAULT_KDF_ITERATIONS", 12_000)
    _seed_account_and_secrets()
    client = _authed_client()
    secret_phrase = "MyBackupPass#987654"

    # 短口令直接 400
    short = client.post("/api/backup/database", json={"passphrase": "short"})
    assert short.status_code == 400
    assert "至少" in short.json()["detail"]

    with caplog.at_level("INFO"):
        resp = client.post(
            "/api/backup/database",
            json={"passphrase": secret_phrase, "include_credentials": True},
        )
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/octet-stream"
    assert ".sqlite3.enc" in resp.headers.get("content-disposition", "")
    assert resp.content.startswith(data_portability.CONTAINER_MAGIC)
    assert b"SQLite format 3" not in resp.content

    # 口令绝不出现在日志或审计表中
    assert secret_phrase not in caplog.text
    audit_rows = db.get_conn().execute("SELECT reason, undo_payload FROM audit_log").fetchall()
    for row in audit_rows:
        assert secret_phrase not in (row["reason"] or "")
        assert secret_phrase not in (row["undo_payload"] or "")

    enc_file = tmp_path / "backup.sqlite3.enc"
    out_db = tmp_path / "restored.sqlite3"
    enc_file.write_bytes(resp.content)

    script_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "decrypt_backup.py")
    env = dict(os.environ, PYTHONUTF8="1", MAILHUB_BACKUP_PASSPHRASE=secret_phrase)
    proc = subprocess.run(
        [sys.executable, script_path, "-i", str(enc_file), "-o", str(out_db)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert out_db.is_file()

    conn = sqlite3.connect(str(out_db))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        acc = conn.execute("SELECT secret_enc FROM accounts WHERE id=1").fetchone()
        assert acc is not None and bool(acc[0])
        msg = conn.execute("SELECT subject FROM messages WHERE id=10").fetchone()
        assert msg[0] == "年度对账单"
    finally:
        conn.close()


def test_backup_without_credentials_scrubs_secrets_and_vacuums_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(data_portability, "DEFAULT_KDF_ITERATIONS", 12_000)
    _seed_account_and_secrets()
    client = _authed_client()

    # 1) 不加密但剔除凭据
    resp_plain = client.post("/api/backup/database", json={"include_credentials": False})
    assert resp_plain.status_code == 200
    raw_sqlite = resp_plain.content
    assert raw_sqlite.startswith(b"SQLite format 3\x00")
    # Fernet 密文统一以 gAAAA 开头，VACUUM 后整个二进制文件里不应有任何残留密文
    assert b"gAAAA" not in raw_sqlite

    plain_db = tmp_path / "scrubbed.sqlite3"
    plain_db.write_bytes(raw_sqlite)
    conn = sqlite3.connect(str(plain_db))
    try:
        acc = conn.execute(
            "SELECT secret_enc, oauth_refresh_enc, oauth_access_enc FROM accounts WHERE id=1"
        ).fetchone()
        assert acc == ("", "", "")
        enc_settings = conn.execute(
            "SELECT COUNT(*) FROM settings WHERE k LIKE '%\\_enc' ESCAPE '\\'"
        ).fetchone()[0]
        assert enc_settings == 0
        # 邮件数据仍然完整保留
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE id=10").fetchone()[0] == 1
    finally:
        conn.close()

    # 2) 同时加密 + 剔除凭据
    resp_enc = client.post(
        "/api/backup/database",
        json={"passphrase": "ScrubbedPass#2026", "include_credentials": False},
    )
    assert resp_enc.status_code == 200
    decrypted, header = data_portability.decrypt_container(resp_enc.content, "ScrubbedPass#2026")
    assert header["include_credentials"] is False
    assert b"gAAAA" not in decrypted


def test_wrong_passphrase_tampered_and_truncated_containers_fail_cleanly(tmp_path, monkeypatch):
    monkeypatch.setattr(data_portability, "DEFAULT_KDF_ITERATIONS", 12_000)
    blob = data_portability.encrypt_container(
        b'{"hello":"world"}',
        "CorrectHorseBatteryStaple",
        fmt="json",
        filename="audit.json",
    )

    # 1. 口令错误
    with pytest.raises(data_portability.BackupDecryptionError, match="口令错误|篡改"):
        data_portability.decrypt_container(blob, "WrongPassphrase#123")

    # 2. 密文/Tag 被篡改 1 个比特
    tampered_cipher = bytearray(blob)
    tampered_cipher[-1] ^= 0x01
    with pytest.raises(data_portability.BackupDecryptionError, match="GCM 认证校验未通过"):
        data_portability.decrypt_container(bytes(tampered_cipher), "CorrectHorseBatteryStaple")

    # 3. 头部 AAD 元数据被篡改（例如把 format 改成 csv）
    tampered_aad = blob.replace(b'"format":"json"', b'"format":"csv "', 1)
    assert tampered_aad != blob
    with pytest.raises(data_portability.BackupDecryptionError, match="GCM 认证校验未通过|损坏"):
        data_portability.decrypt_container(tampered_aad, "CorrectHorseBatteryStaple")

    # 4. 截断文件（魔数截断、头部截断、密文截断）
    for cut in (3, 15, len(blob) - 20):
        with pytest.raises(data_portability.BackupDecryptionError, match="截断|过短"):
            data_portability.decrypt_container(blob[:cut], "CorrectHorseBatteryStaple")

    # 5. CLI 工具遇到错口令与篡改文件时返回非零退出码与可读中文报错，且不留残缺输出文件
    enc_path = tmp_path / "tampered.json.enc"
    out_path = tmp_path / "out.json"
    enc_path.write_bytes(bytes(tampered_cipher))
    script_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "decrypt_backup.py")
    proc = subprocess.run(
        [
            sys.executable,
            script_path,
            "-i",
            str(enc_path),
            "-o",
            str(out_path),
            "--passphrase",
            "CorrectHorseBatteryStaple",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=dict(os.environ, PYTHONUTF8="1"),
        check=False,
    )
    assert proc.returncode == 1
    assert "GCM 认证校验未通过" in proc.stderr
    assert not out_path.exists()


def test_encrypted_audit_export_post_json_and_csv(monkeypatch):
    monkeypatch.setattr(data_portability, "DEFAULT_KDF_ITERATIONS", 12_000)
    _seed_account_and_secrets()
    client = _authed_client()

    j_enc = client.post(
        "/api/audit/export",
        json={"format": "json", "limit": 50, "passphrase": "AuditExportKey#2026"},
    )
    assert j_enc.status_code == 200
    assert j_enc.headers["content-type"] == "application/octet-stream"
    assert ".json.enc" in j_enc.headers.get("content-disposition", "")
    plain_json, j_hdr = data_portability.decrypt_container(j_enc.content, "AuditExportKey#2026")
    assert j_hdr["format"] == "json"
    parsed = json.loads(plain_json.decode("utf-8"))
    assert parsed["returned"] >= 1

    c_enc = client.post(
        "/api/audit/export",
        json={"format": "csv", "limit": 50, "passphrase": "AuditExportKey#2026"},
    )
    assert c_enc.status_code == 200
    assert ".csv.enc" in c_enc.headers.get("content-disposition", "")
    plain_csv, c_hdr = data_portability.decrypt_container(c_enc.content, "AuditExportKey#2026")
    assert c_hdr["format"] == "csv"
    assert plain_csv.startswith(b"\xef\xbb\xbfid,ts,iso_time")
