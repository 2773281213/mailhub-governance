"""实用性与架构改进回归测试：
- 可扩展邮箱连接器抽象与瞬时网络重试（connectors.py）
- Outlook 设备码账户刷新令牌修复（oauth_auth.py）
- 单账户连续同步失败指数退避（sync.py）
- 账户校验/脱敏错误、Cookie 安全策略、/vendor 路由健壮性（app.py）
- 人工分类纠偏（单封/批量）+ 一键建规则 + 审计撤销 + 三省六部裁决溯源
- 自定义规则编辑、关键词模式、只读规则模拟器与存量应用
- 一键本机启动脚本（scripts/run_local.py）
"""
import imaplib
import json
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as mailhub_app  # noqa: E402
import connectors  # noqa: E402
import db  # noqa: E402
import governance  # noqa: E402
import oauth_auth  # noqa: E402
import sessions  # noqa: E402
import sync  # noqa: E402
from scripts import run_local  # noqa: E402
from security import encrypt, hash_password  # noqa: E402

PASSWORD = "usability-test-password"


@pytest.fixture
def client():
    db.init_db()
    oauth_auth.init_oauth_db()
    conn = db.get_conn()
    for tbl in ("governance_decisions", "governance_runs", "messages", "rules", "audit_log", "accounts"):
        conn.execute(f"DELETE FROM {tbl}")
    conn.commit()
    db.set_setting("admin_hash", hash_password(PASSWORD))
    sessions.revoke_all_sessions()
    mailhub_app.login_throttle = sessions.LoginThrottle()
    c = TestClient(mailhub_app.app, base_url="https://testserver")
    r = c.post("/api/login", json={"password": PASSWORD})
    assert r.status_code == 200
    return c


def _seed_account_and_messages():
    conn = db.get_conn()
    cur = conn.execute(
        """INSERT INTO accounts(name, email, provider, auth_type, imap_host, imap_port,
                                secret_enc, color, enabled)
           VALUES('测试邮', 'me@example.test', 'custom', 'password', 'imap.example.test', 993,
                  ?, '#3b82f6', 1)""",
        (encrypt("app-pass"),),
    )
    acc_id = int(cur.lastrowid)
    now = time.time()
    rows = [
        (101, "<m1@example.test>", "AWS Monthly Invoice #1024", "AWS Billing", "billing@aws.example",
         "Your total is $42.50", "账单", 1, 0, "none", ""),
        (102, "<m2@example.test>", "Weekly Product Digest", "News", "digest@vendor.example",
         "Top stories this week", "其他", 0, 0, "none", ""),
        (103, "<m3@example.test>", "Urgent Account Verify", "PayPal Support", "phish@evil.example",
         "Click http://1.2.3.4/login", "可疑", 0, 1, "high", "发件域冒用品牌"),
        (104, "<m4@example.test>", "Project Alpha Spec", "Alice", "alice@team.example",
         "Please review spec v2", "其他", 1, 1, "none", ""),
    ]
    ids = []
    for i, (uid, mid, subj, sname, saddr, body, cat, has_att, unread, rlvl, rreason) in enumerate(rows):
        c = conn.execute(
            """INSERT INTO messages(account_id, uid, msg_id, subject, sender_name, sender_addr,
                                    date_ts, body_text, category, summary, has_attach, unread,
                                    risk_level, risk_reasons, governance_version,
                                    governance_ministry, governance_source, governance_reason,
                                    governance_ts)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (acc_id, uid, mid, subj, sname, saddr, now - i * 600, body, cat, subj,
             has_att, unread, rlvl, rreason, governance.VERSION,
             "刑部" if cat == "可疑" else "吏部", "rule", "本地规则初判", now - i * 600),
        )
        ids.append(int(c.lastrowid))
    conn.commit()
    return acc_id, ids


# ---------------- 1. 可扩展连接器与瞬时重试 ----------------

class _DummySession:
    def __init__(self, marker: str):
        self.marker = marker

    def select_inbox(self) -> int:
        return 1

    def search_uids(self, last_uid: int) -> list[int]:
        return []

    def fetch_messages(self, uids: list[int]):
        return [], set()

    def fetch_flags(self, uids: list[int]):
        return {}

    def mark_read(self, uids: list[int], read: bool = True):
        return None

    def delete(self, uids: list[int]) -> str:
        return "ok"

    def close(self):
        return None


def test_connector_registry_resolution_and_api(client):
    class CustomConnector(connectors.MailConnector):
        key = "custom_proto"
        capabilities = connectors.ConnectorCapabilities(
            protocol="custom-api",
            supports_oauth=True,
            supports_password=False,
            description="测试用自定义协议连接器",
        )

        def can_handle(self, account: dict) -> bool:
            return account.get("provider") == "custom_proto_test"

        def open_session(self, account: dict, secret: str):
            return _DummySession(f"custom:{account.get('email')}:{secret}")

    inst = CustomConnector()
    connectors.registry.register(inst, priority=5)
    try:
        sess = connectors.open_session(
            {"provider": "custom_proto_test", "email": "a@b.test"}, "tok", retry=False)
        assert isinstance(sess, _DummySession)
        assert sess.marker == "custom:a@b.test:tok"

        r = client.get("/api/connectors")
        assert r.status_code == 200
        keys = [item["key"] for item in r.json()["items"]]
        assert "imap" in keys and "custom_proto" in keys
    finally:
        connectors.registry.unregister("custom_proto")


def test_connector_retries_transient_error_but_not_auth_error(monkeypatch):
    calls = {"n": 0}

    def flaky_open(_acc, _secret):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("transient read timeout")
        return _DummySession("recovered")

    monkeypatch.setattr(connectors.mail_client, "open_session", flaky_open)
    sess = connectors.registry.open_session(
        {"provider": "custom", "imap_host": "imap.example.test"},
        "sec", retry=True, sleep_fn=lambda _s: None,
    )
    assert isinstance(sess, _DummySession) and sess.marker == "recovered"
    assert calls["n"] == 2

    # 认证/协议/拒绝连接错误不得重试
    for exc in (imaplib.IMAP4.error("LOGIN failed"), RuntimeError("bad token"),
                ConnectionRefusedError("refused")):
        bad_calls = {"n": 0}

        def fail_once(_acc, _secret, _e=exc):
            bad_calls["n"] += 1
            raise _e

        monkeypatch.setattr(connectors.mail_client, "open_session", fail_once)
        with pytest.raises(type(exc)):
            connectors.registry.open_session(
                {"provider": "custom"}, "sec", retry=True, sleep_fn=lambda _s: None)
        assert bad_calls["n"] == 1


# ---------------- 2. Outlook 设备码 Token 刷新修复 ----------------

def test_outlook_device_flow_token_refresh_without_client_secret(monkeypatch):
    db.init_db()
    oauth_auth.init_oauth_db()
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "ms-public-client-id")
    monkeypatch.delenv("MICROSOFT_CLIENT_SECRET", raising=False)
    db.set_setting("microsoft_oauth_client_id", "")
    db.set_setting("microsoft_oauth_client_secret_enc", "")

    posted = []

    def fake_post(url, data=None, timeout=20):
        posted.append(dict(data or {}))
        return SimpleNamespace(
            status_code=200,
            text="{}",
            json=lambda: {
                "access_token": "new-device-access",
                "refresh_token": "new-device-refresh",
                "expires_in": 3600,
            },
        )

    monkeypatch.setattr(oauth_auth.httpx, "post", fake_post)
    token = oauth_auth.refresh_provider_token(
        "outlook", "old-refresh", "ms-public-client-id", "offline_access IMAP.AccessAsUser.All")
    assert token["access_token"] == "new-device-access"
    assert len(posted) == 1
    assert posted[0]["client_id"] == "ms-public-client-id"
    assert "client_secret" not in posted[0]


def test_outlook_public_token_retries_without_secret_on_aadsts700025(monkeypatch):
    db.init_db()
    oauth_auth.init_oauth_db()
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "ms-client-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "ms-browser-secret")
    db.set_setting("microsoft_oauth_client_id", "")
    db.set_setting("microsoft_oauth_client_secret_enc", "")

    posted = []

    def fake_post(url, data=None, timeout=20):
        posted.append(dict(data or {}))
        if "client_secret" in (data or {}):
            return SimpleNamespace(
                status_code=400,
                text="AADSTS700025: Client is public so neither client_assertion nor client_secret should be presented.",
                json=lambda: {
                    "error": "invalid_client",
                    "error_description": "AADSTS700025: Client is public...",
                },
            )
        return SimpleNamespace(
            status_code=200,
            text="{}",
            json=lambda: {"access_token": "recovered-access", "expires_in": 3600},
        )

    monkeypatch.setattr(oauth_auth.httpx, "post", fake_post)
    token = oauth_auth.refresh_provider_token(
        "outlook", "old-refresh", "ms-client-id", "offline_access IMAP.AccessAsUser.All")
    assert token["access_token"] == "recovered-access"
    assert len(posted) == 2
    assert "client_secret" in posted[0]
    assert "client_secret" not in posted[1]


# ---------------- 3. 单账户连续失败自动退避 ----------------

def test_sync_engine_failure_backoff_and_manual_reset():
    acc_id = 99988
    now = 1_700_000_000.0
    sync.forget_account(acc_id)
    try:
        # 第 1 次失败不退避
        sync._record_sync_failure(acc_id, now=now)
        assert sync._in_backoff(acc_id, now=now) is False
        # 第 2 次连续失败进入 120s 退避
        sync._record_sync_failure(acc_id, now=now)
        sync._set_status(acc_id, "error", "timeout")
        assert sync._in_backoff(acc_id, now=now + 10) is True
        assert sync._in_backoff(acc_id, now=now + 121) is False
        st = sync.get_status()[str(acc_id)]
        assert st["failures"] == 2 and st["next_retry_ts"] == now + sync.FAIL_BACKOFF_BASE
        # 手动 trigger 立即清除退避
        sync.engine.trigger(acc_id)
        assert sync._in_backoff(acc_id, now=now + 10) is False
    finally:
        sync.forget_account(acc_id)


# ---------------- 4. 账户校验、错误脱敏、Cookie 策略与 /vendor 路由 ----------------

def test_account_port_validation_and_friendly_probe_error(client, monkeypatch):
    r = client.post("/api/accounts", json={
        "name": "BadPort",
        "email": "user@custom.example",
        "provider": "custom",
        "auth_type": "password",
        "imap_host": "imap.custom.example",
        "imap_port": 70000,
        "secret": "pw",
    })
    assert r.status_code == 400
    assert "端口" in r.json()["detail"]

    def fake_probe(_acc, _cred):
        raise ConnectionRefusedError("[WinError 10061] raw os detail")

    monkeypatch.setattr(oauth_auth, "probe_connection", fake_probe)
    r2 = client.post("/api/accounts", json={
        "name": "Refused",
        "email": "user@custom.example",
        "provider": "custom",
        "auth_type": "password",
        "imap_host": "imap.custom.example",
        "imap_port": 993,
        "secret": "pw",
    })
    assert r2.status_code == 400
    detail = r2.json()["detail"]
    assert "WinError" not in detail
    assert "连接" in detail


def test_vendor_missing_returns_404_and_blocks_traversal(client):
    r1 = client.get("/vendor/echarts.min.js")
    assert r1.status_code == 404
    r2 = client.get("/vendor/../app.py")
    assert r2.status_code == 404


def test_secure_cookie_policy(monkeypatch):
    def _req(scheme, host, headers=None):
        return SimpleNamespace(
            url=SimpleNamespace(scheme=scheme, hostname=host),
            headers=headers or {},
        )

    monkeypatch.delenv("MAILHUB_PUBLIC_URL", raising=False)
    assert mailhub_app._use_secure_cookie(_req("https", "mail.example")) is True
    assert mailhub_app._use_secure_cookie(_req("http", "127.0.0.1")) is False
    assert mailhub_app._use_secure_cookie(_req("http", "localhost")) is False
    assert mailhub_app._use_secure_cookie(
        _req("http", "127.0.0.1", {"x-forwarded-proto": "https"})) is True
    assert mailhub_app._use_secure_cookie(_req("http", "192.168.1.20")) is False

    monkeypatch.setenv("MAILHUB_PUBLIC_URL", "https://mail.example.com")
    assert mailhub_app._use_secure_cookie(_req("http", "192.168.1.20")) is True


# ---------------- 5. 人工分类纠偏、一键规则、撤销与裁决溯源 ----------------

def test_manual_category_correction_with_rule_clear_risk_and_undo(client):
    _acc_id, ids = _seed_account_and_messages()
    risky_id = ids[2]  # phish@evil.example, category=可疑, risk_level=high

    # 人工纠正为「通知」、清除误报风险并按发件人建规则
    r = client.post(f"/api/messages/{risky_id}/category", json={
        "category": "通知",
        "clear_risk": True,
        "create_rule": "sender",
    })
    assert r.status_code == 200
    data = r.json()
    assert data["category"] == "通知"
    assert data["risk_level"] == "none"
    assert data["rule_id"] > 0
    audit_id = data["audit_id"]

    # 验证审计筛选
    aud = client.get("/api/audit?action=change_category&allowed=1").json()
    assert aud["total"] >= 1
    assert any(item["id"] == audit_id and item["reversible"] == 1 for item in aud["items"])

    # 撤销应完整恢复原分类与风险等级
    u = client.post(f"/api/audit/{audit_id}/undo")
    assert u.status_code == 200 and u.json()["restored"] == 1
    row = db.get_conn().execute(
        "SELECT category, risk_level, risk_reasons FROM messages WHERE id=?",
        (risky_id,),
    ).fetchone()
    assert row["category"] == "可疑"
    assert row["risk_level"] == "high"
    assert "冒用品牌" in row["risk_reasons"]


def test_batch_category_is_reversible(client):
    _acc_id, ids = _seed_account_and_messages()
    targets = [ids[1], ids[3]]
    r = client.post("/api/messages/batch-category", json={
        "ids": targets,
        "category": "重要",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2 and body["reversible"] is True

    # 撤销批量分类修正
    u = client.post(f"/api/audit/{body['audit_id']}/undo")
    assert u.status_code == 200 and u.json()["restored"] == 2
    cats = [
        r["category"]
        for r in db.get_conn().execute(
            "SELECT category FROM messages WHERE id IN (?,?)", tuple(targets)
        ).fetchall()
    ]
    assert cats == ["其他", "其他"]


def test_decisions_trace_runs_and_message_filters(client):
    _acc_id, ids = _seed_account_and_messages()
    conn = db.get_conn()
    cur = conn.execute(
        """INSERT INTO governance_runs(version, trigger, status, started_ts, finished_ts,
                                       selected_count, processed_count, ai_count, fallback_count,
                                       suspicious_count, error_count)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (governance.VERSION, "manual", "done", time.time() - 5, time.time(), 4, 4, 0, 0, 1, 0),
    )
    run_id = int(cur.lastrowid)
    conn.execute(
        """INSERT INTO governance_decisions(run_id, message_id, ts, version, ministry,
                                            category_before, category_after, confidence,
                                            source, fallback, reason, evidence)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (run_id, ids[0], time.time(), governance.VERSION, "户部",
         "其他", "账单", 0.92, "rule", "", "匹配账单发票特征",
         json.dumps({"rule_cat": "账单", "bulk": False, "has_attach": True})),
    )
    conn.commit()

    # 裁决溯源 API
    dec = client.get(f"/api/messages/{ids[0]}/decisions")
    assert dec.status_code == 200
    dbody = dec.json()
    assert dbody["current"]["category"] == "账单"
    assert len(dbody["decisions"]) == 1
    assert dbody["decisions"][0]["evidence"]["has_attach"] is True

    # 治理批次轨迹 API
    runs = client.get("/api/governance/runs")
    assert runs.status_code == 200
    assert len(runs.json()["items"]) >= 1

    # 含附件 & 有风险筛选（列表 + 全选 IDs 一致）
    att_list = client.get("/api/messages?has_attach=1").json()
    att_ids = client.get("/api/messages/ids?has_attach=1").json()
    assert att_list["total"] == 2
    assert set(att_ids["ids"]) == {ids[0], ids[3]}

    risk_list = client.get("/api/messages?risk=any").json()
    assert risk_list["total"] == 1
    assert risk_list["items"][0]["id"] == ids[2]


# ---------------- 6. 自定义规则编辑、关键词模式、模拟器与存量应用 ----------------

def test_rule_preview_edit_contains_mode_and_apply_protects_risky_mail(client):
    _acc_id, ids = _seed_account_and_messages()

    # 预览只读，不修改数据库
    prev = client.post("/api/rules/preview", json={
        "field": "subject",
        "pattern": "Project Alpha",
        "category": "重要",
        "match_mode": "contains",
    })
    assert prev.status_code == 200
    pdata = prev.json()
    assert pdata["matched"] == 1 and pdata["would_change"] == 1
    assert pdata["samples"][0]["id"] == ids[3]

    # 创建关键词规则 + 会命中高风险邮件的规则
    r1 = client.post("/api/rules", json={
        "name": "Alpha 项目",
        "field": "subject",
        "pattern": "Project Alpha",
        "category": "重要",
        "priority": 20,
        "enabled": True,
        "match_mode": "contains",
    })
    assert r1.status_code == 200
    rule_id = r1.json()["id"]

    # 即使规则写成了匹配钓鱼发件人，apply 也绝不覆写中高风险邮件
    r_risk = client.post("/api/rules", json={
        "name": "尝试覆写高危",
        "field": "sender",
        "pattern": "evil.example",
        "category": "通知",
        "priority": 10,
        "enabled": True,
        "match_mode": "contains",
    })
    assert r_risk.status_code == 200

    # 编辑规则名称与启用状态
    upd = client.put(f"/api/rules/{rule_id}", json={
        "name": "Alpha 核心项目",
        "field": "subject",
        "pattern": "Project Alpha",
        "category": "重要",
        "priority": 15,
        "enabled": True,
        "match_mode": "contains",
    })
    assert upd.status_code == 200
    assert client.put("/api/rules/999999", json={
        "field": "subject", "pattern": "x", "category": "重要",
    }).status_code == 404

    # 存量应用
    ap = client.post("/api/rules/apply")
    assert ap.status_code == 200
    assert ap.json()["updated"] == 1

    conn = db.get_conn()
    assert conn.execute("SELECT category FROM messages WHERE id=?", (ids[3],)).fetchone()["category"] == "重要"
    # 高风险邮件保持「可疑」
    assert conn.execute("SELECT category FROM messages WHERE id=?", (ids[2],)).fetchone()["category"] == "可疑"


# ---------------- 7. 一键本机启动脚本 ----------------

def test_run_local_env_generation_and_loading(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    created = run_local.ensure_env_file(env_path)
    assert created is True
    assert env_path.is_file()
    content = env_path.read_text(encoding="utf-8")
    assert "MAILHUB_SECRET=" in content
    assert run_local.PLACEHOLDER not in content

    # 二次调用不覆盖
    assert run_local.ensure_env_file(env_path) is False

    # load_dotenv 加载尚未设置的变量，不覆盖外部已设置变量
    monkeypatch.delenv("MAILHUB_TZ", raising=False)
    monkeypatch.setenv("MAILHUB_PUBLIC_URL", "http://custom.local:9000")
    assert run_local.load_dotenv(env_path) is True
    assert os.environ["MAILHUB_TZ"] == "Asia/Shanghai"
    assert os.environ["MAILHUB_PUBLIC_URL"] == "http://custom.local:9000"
