"""服务商注册表与账户接口：认证方式只在 providers.py 定义一次。"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import app as mailhub_app  # noqa: E402
import db  # noqa: E402
import oauth_auth  # noqa: E402
import providers  # noqa: E402


@pytest.fixture
def clean_accounts(monkeypatch):
    db.init_db()
    oauth_auth.init_oauth_db()
    conn = db.get_conn()
    conn.execute("DELETE FROM accounts")
    conn.commit()
    probes = []
    monkeypatch.setattr(oauth_auth, "probe_connection",
                        lambda account, secret: probes.append(account))
    monkeypatch.setattr(mailhub_app.sync.engine, "trigger", lambda _id: None)
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MICROSOFT_CLIENT_ID",
                 "MICROSOFT_CLIENT_SECRET", "NETEASE_CLIENT_ID"):
        monkeypatch.delenv(name, raising=False)
    yield probes
    conn.execute("DELETE FROM accounts")
    conn.commit()


# ---------------- 注册表 ----------------

def test_every_provider_has_a_consistent_definition():
    for key, meta in providers.PROVIDERS.items():
        assert meta.key == key and meta.label
        assert meta.secret is not None or meta.oauth, key
        if meta.secret:
            assert meta.secret.kind in providers.SECRET_METHODS
            assert meta.secret.input_label
            if meta.secret.kind == providers.APP_PASSWORD:
                assert meta.secret.setup_url.startswith("https://"), key
                assert meta.secret.steps, key
        if key != "custom":
            assert meta.imap_host, key
        if meta.oauth == "netease":
            assert meta.oauth_imap_host.startswith("imapmail.") and meta.send_imap_id


def test_domains_are_unique():
    seen = {}
    for meta in providers.PROVIDERS.values():
        for domain in meta.domains:
            assert domain not in seen, (domain, seen.get(domain), meta.key)
            seen[domain] = meta.key


@pytest.mark.parametrize("email, expected", [
    ("a@QQ.com", "qq"), ("a@foxmail.com", "qq"), ("a@163.com", "163"),
    ("a@vip.126.com", "vip126"), ("a@googlemail.com", "gmail"), ("a@hotmail.com", "outlook"),
    ("a@company.example", "custom"), ("not-an-email", "custom"),
    ("a@Yahoo.com", "yahoo"), ("a@ymail.com", "yahoo"), ("a@yahoo.com.tw", "yahoo"),
    ("a@yahoo.co.jp", "custom"),
    ("a@icloud.com", "icloud"), ("a@ME.com", "icloud"), ("a@mac.com", "icloud"),
    ("a@aliyun.com", "aliyun"),
    ("a@fastmail.com", "fastmail"), ("a@fastmail.fm", "fastmail"),
    ("a@messagingengine.com", "fastmail"),
    ("a@zohomail.com", "zoho"), ("a@zoho.com", "zoho"), ("a@zohomail.cn", "custom"),
])
def test_detect(email, expected):
    assert providers.detect(email) == expected


def test_hosts_by_auth_type():
    assert providers.get("163").host_for("password") == "imap.163.com"
    assert providers.get("163").host_for("oauth") == "imapmail.163.com"
    assert providers.get("gmail").host_for("oauth") == "imap.gmail.com"


# ---------------- 对前端公开的认证方式 ----------------

def test_methods_follow_deployment_configuration(clean_accounts, monkeypatch):
    public = oauth_auth.public_providers()
    assert [m["type"] for m in public["gmail"]["methods"]] == ["app_password"]
    assert public["outlook"]["methods"] == []
    assert "Microsoft OAuth" in public["outlook"]["unavailable"]
    assert "Microsoft 登录导入" in public["outlook"]["oauth_hint"]

    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "ms-id")
    monkeypatch.setenv("NETEASE_CLIENT_ID", "approved-appid")
    public = oauth_auth.public_providers()
    assert [m["type"] for m in public["gmail"]["methods"]] == ["oauth_browser", "app_password"]
    assert [m["type"] for m in public["outlook"]["methods"]] == ["oauth_device"]
    assert [m["type"] for m in public["163"]["methods"]] == ["oauth_browser", "app_password"]
    assert public["outlook"]["unavailable"] == ""
    # 只配置了设备码也算可用，不再提示去配置
    assert public["outlook"]["oauth_hint"] == ""
    assert "g-secret" not in repr(public) and "g-id" not in repr(public)


def test_secret_method_carries_its_own_guide(clean_accounts):
    method = oauth_auth.public_providers()["exmail"]["methods"][0]
    assert method["type"] == "app_password"
    assert method["input_label"] == "企业邮客户端专用密码"
    assert method["setup_url"] == "https://exmail.qq.com/"
    assert method["steps"]


# ---------------- 账户接口 ----------------

def _body(**kw):
    data = {"email": "user@163.com", "secret": "auth-code"}
    data.update(kw)
    return mailhub_app.AccountBody(**data)


def test_password_account_uses_registry_host(clean_accounts):
    result = asyncio.run(mailhub_app.create_account(_body(imap_host="evil.example")))
    row = db.get_conn().execute("SELECT * FROM accounts WHERE id=?", (result["id"],)).fetchone()
    assert row["provider"] == "163" and row["imap_host"] == "imap.163.com"
    assert clean_accounts[0]["imap_host"] == "imap.163.com"


def test_custom_account_requires_host(clean_accounts):
    with pytest.raises(mailhub_app.HTTPException, match="IMAP 服务器"):
        asyncio.run(mailhub_app.create_account(_body(email="me@company.example")))
    result = asyncio.run(mailhub_app.create_account(
        _body(email="me@company.example", imap_host="mail.company.example", imap_port=1993)))
    row = db.get_conn().execute("SELECT * FROM accounts WHERE id=?", (result["id"],)).fetchone()
    assert (row["imap_host"], row["imap_port"]) == ("mail.company.example", 1993)


def test_oauth_only_provider_rejects_passwords(clean_accounts):
    with pytest.raises(mailhub_app.HTTPException, match="只能通过 OAuth") as exc_info:
        asyncio.run(mailhub_app.create_account(_body(email="me@outlook.com")))
    assert exc_info.value.status_code == 400


def test_duplicate_account_is_rejected(clean_accounts):
    asyncio.run(mailhub_app.create_account(_body()))
    with pytest.raises(mailhub_app.HTTPException) as exc_info:
        asyncio.run(mailhub_app.create_account(_body(email="User@163.com")))
    assert exc_info.value.status_code == 409
    count = db.get_conn().execute("SELECT COUNT(*) c FROM accounts").fetchone()["c"]
    assert count == 1


def test_yahoo_uses_app_password_only(clean_accounts):
    yahoo = oauth_auth.public_providers()["yahoo"]
    assert yahoo["host"] == "imap.mail.yahoo.com" and yahoo["port"] == 993
    assert [m["type"] for m in yahoo["methods"]] == ["app_password"]
    method = yahoo["methods"][0]
    assert method["setup_url"].startswith("https://login.yahoo.com/")
    assert method["steps"] and method["troubleshoot"]
    # 没有 OAuth 通道，也就不提示去配置 OAuth
    assert yahoo["oauth"] == {"browser": False, "device": False} and yahoo["oauth_hint"] == ""
    assert not providers.needs_imap_id("yahoo")


def test_new_app_password_presets_expose_guides_and_keep_custom_last(clean_accounts):
    keys = list(providers.PROVIDERS)
    assert keys[-1] == "custom"
    public = oauth_auth.public_providers()
    expected_hosts = {
        "icloud": "imap.mail.me.com",
        "aliyun": "imap.aliyun.com",
        "alimail": "imap.qiye.aliyun.com",
        "fastmail": "imap.fastmail.com",
        "zoho": "imap.zoho.com",
    }
    for key, host in expected_hosts.items():
        info = public[key]
        assert info["host"] == host and info["port"] == 993
        assert [m["type"] for m in info["methods"]] == ["app_password"]
        assert not providers.needs_imap_id(key)
    assert "HT202304" in public["icloud"]["methods"][0]["troubleshoot"]
    assert "email 字段" in public["icloud"]["methods"][0]["troubleshoot"]
    assert "imappro.zoho.com" in public["zoho"]["note"]


def test_wrong_password_hint_names_the_app_password(clean_accounts, monkeypatch):
    def reject(_account, _secret):
        raise RuntimeError("b'[AUTHENTICATIONFAILED] LOGIN Invalid credentials'")

    monkeypatch.setattr(oauth_auth, "probe_connection", reject)
    body = mailhub_app.AccountBody(email="someone@yahoo.com", secret="web-password")
    with pytest.raises(mailhub_app.HTTPException) as err:
        asyncio.run(mailhub_app.create_account(body))
    assert "Yahoo 应用专用密码" in err.value.detail and "不是网页登录密码" in err.value.detail

    # 网络类错误不加这条提示
    monkeypatch.setattr(oauth_auth, "probe_connection",
                        lambda *_: (_ for _ in ()).throw(TimeoutError("timed out")))
    with pytest.raises(mailhub_app.HTTPException) as err:
        asyncio.run(mailhub_app.create_account(
            mailhub_app.AccountBody(email="someone@yahoo.com", secret="x")))
    assert "应用专用密码" not in err.value.detail
