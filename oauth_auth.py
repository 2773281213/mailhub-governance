"""邮箱 OAuth 登录、令牌刷新与统一账户接入。"""
import asyncio
import base64
import hashlib
import html
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import quote, urlencode, urlparse

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

import connectors
import providers
from db import get_conn, get_setting, set_setting
from security import decrypt, encrypt

router = APIRouter()

_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,189}$")
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
# 未设置 MAILHUB_PUBLIC_URL 时只在本机可用；生产部署必须显式配置公网 HTTPS 地址，
# 否则 OAuth 回调会指向一个不属于部署者的域名。
_PUBLIC_URL = "http://127.0.0.1:8018"
_BROWSER_TTL = 600
# 浏览器登录允许的客户端类型：web 为网页弹窗，android 为 Custom Tabs
_OAUTH_CLIENTS = ("web", "android")
_NETEASE_TOKEN_TTL = 3650 * 86400
_OUTLOOK_NETEASE_APP_ID = "rjg1fubwqzie5unhx6"
_OUTLOOK_GOOGLE_CLIENT_ID = (
    "445112211283-sk04feuogpcjd3dq8eshrdnr4bpm1sfk.apps.googleusercontent.com"
)
_OUTLOOK_OAUTH_HOST = "olmoauth.outlook.com"
# 以上三个常量只用于拒绝：它们是 Outlook 与 Google/网易之间的私有注册，
# MailHub 不能借用别家客户端的身份，必须使用部署者自己申请的客户端。
_refresh_locks: dict[int, threading.Lock] = {}
_refresh_locks_guard = threading.Lock()

_OAUTH_SPECS = {
    "outlook": {
        "authorize_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "device_url": "https://login.microsoftonline.com/common/oauth2/v2.0/devicecode",
        "client_id_env": "MICROSOFT_CLIENT_ID",
        "client_secret_env": "MICROSOFT_CLIENT_SECRET",
        "settings_prefix": "microsoft",
        "scope": "https://outlook.office.com/IMAP.AccessAsUser.All offline_access",
        "prompt": "select_account",
    },
    "gmail": {
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "client_id_env": "GOOGLE_CLIENT_ID",
        "client_secret_env": "GOOGLE_CLIENT_SECRET",
        "settings_prefix": "google",
        "scope": "https://mail.google.com/",
        "prompt": "consent select_account",
    },
}

class OAuthError(RuntimeError):
    def __init__(self, message: str, *, reauth_required: bool = False):
        super().__init__(message)
        self.reauth_required = reauth_required


class OAuthStartBody(BaseModel):
    provider: str
    email: str
    name: str = ""
    color: str = "#38bdf8"
    poll_interval: int = 300
    account_id: int = 0
    # 发起登录的客户端：android 时回调页要额外给出 mailhub:// 返回入口
    client: str = "web"


class DevicePollBody(BaseModel):
    transaction_id: str


def normalize_account_identity(provider: str, email_addr: str) -> tuple[str, str]:
    """规范化并校验服务商和邮箱地址。"""
    normalized_provider = provider.strip().lower()
    normalized_email = email_addr.strip().lower()
    if providers.get(normalized_provider) is None:
        raise HTTPException(status_code=400, detail="不支持的邮箱服务商")
    if not _EMAIL_RE.fullmatch(normalized_email):
        raise HTTPException(status_code=400, detail="邮箱地址格式不正确")
    return normalized_provider, normalized_email


def _validate_reauth_target(account_id: int, provider: str, email_addr: str):
    if not account_id:
        return
    row = get_conn().execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="账户不存在")
    same_identity = (
        row["provider"] == provider
        and row["email"].strip().lower() == email_addr
    )
    if not same_identity:
        raise HTTPException(
            status_code=400,
            detail="OAuth 账户的服务商和邮箱地址不能直接修改，请重新添加账户",
        )


def init_oauth_db():
    """创建 OAuth 临时事务表，并为旧账户补充兼容列。"""
    conn = get_conn()
    conn.execute("""CREATE TABLE IF NOT EXISTS oauth_transactions(
        id TEXT PRIMARY KEY,
        state_hash TEXT DEFAULT '',
        provider TEXT NOT NULL,
        flow TEXT NOT NULL,
        email TEXT NOT NULL,
        display_name TEXT DEFAULT '',
        color TEXT DEFAULT '#38bdf8',
        sync_interval INTEGER DEFAULT 300,
        account_id INTEGER DEFAULT 0,
        client_id TEXT DEFAULT '',
        scope TEXT DEFAULT '',
        redirect_uri TEXT DEFAULT '',
        verifier_enc TEXT DEFAULT '',
        device_code_enc TEXT DEFAULT '',
        expires_ts REAL NOT NULL,
        next_poll_ts REAL DEFAULT 0,
        oauth_interval INTEGER DEFAULT 5,
        created_ts REAL NOT NULL
    )""")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_oauth_state ON oauth_transactions(state_hash) WHERE state_hash != ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_oauth_expiry ON oauth_transactions(expires_ts)")
    for sql in (
        "ALTER TABLE accounts ADD COLUMN oauth_client_id TEXT DEFAULT ''",
        "ALTER TABLE accounts ADD COLUMN oauth_scope TEXT DEFAULT ''",
        "ALTER TABLE accounts ADD COLUMN oauth_reauth_required INTEGER DEFAULT 0",
    ):
        try:
            conn.execute(sql)
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise
    # App 需要轮询登录结果，事务因此从「取出即删」改为保留到过期：
    # status 记录消费与最终结果，client 区分网页弹窗和安卓 Custom Tabs。
    for sql in (
        "ALTER TABLE oauth_transactions ADD COLUMN status TEXT DEFAULT 'pending'",
        "ALTER TABLE oauth_transactions ADD COLUMN result_account_id INTEGER DEFAULT 0",
        "ALTER TABLE oauth_transactions ADD COLUMN result_message TEXT DEFAULT ''",
        "ALTER TABLE oauth_transactions ADD COLUMN client TEXT DEFAULT 'web'",
    ):
        try:
            conn.execute(sql)
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise
    _require_reauth_for_borrowed_identities(conn)
    conn.commit()


def _require_reauth_for_borrowed_identities(conn):
    """借用他人客户端身份登录的账户必须用部署者自己的客户端重新授权（幂等）。

    - 旧版 Outlook 设备码登录使用 Thunderbird 的 Client ID，账户上没有记录 oauth_client_id；
    - 网易 outlook 通道复用了 Outlook 的合作方 appid。
    """
    message = "该账户使用的是已停用的借用登录身份，请配置自有 OAuth 客户端后重新登录"
    conn.execute(
        """UPDATE accounts SET oauth_reauth_required=1, last_error=?
           WHERE auth_type='oauth' AND oauth_reauth_required=0
             AND ((provider='outlook' AND COALESCE(oauth_client_id, '')='')
                  OR oauth_client_id=?)""",
        (message, _OUTLOOK_NETEASE_APP_ID),
    )


def _normalize_start(body: OAuthStartBody, expected_provider: str = "") -> dict:
    provider, email_addr = normalize_account_identity(body.provider, body.email)
    if expected_provider and provider != expected_provider:
        raise HTTPException(status_code=400, detail="认证服务商不匹配")
    account_id = max(0, int(body.account_id or 0))
    _validate_reauth_target(account_id, provider, email_addr)
    return {
        "provider": provider,
        "email": email_addr,
        "name": (body.name or email_addr).strip()[:100],
        "color": normalize_color(body.color),
        "poll_interval": min(86400, max(60, int(body.poll_interval or 300))),
        "account_id": account_id,
        "client": normalize_client(body.client),
    }


def normalize_client(value: str) -> str:
    """发起登录的客户端类型：只接受 web 与 android，其余值一律拒绝。"""
    client = (value or "web").strip().lower()
    if client not in _OAUTH_CLIENTS:
        raise HTTPException(status_code=400, detail="不支持的客户端类型")
    return client


def normalize_color(value: str) -> str:
    """把账户颜色规范成 #RRGGBB；不合法（含 CSS 注入尝试）时退回默认的浅蓝。"""
    return value if _COLOR_RE.fullmatch(value or "") else "#38bdf8"


def detect_provider(email_addr: str) -> str:
    return providers.detect(email_addr)


def oauth_client_identity_error(provider: str, client_id: str) -> str:
    """Reject OAuth registrations that are bound to Outlook's app or backend."""
    normalized_id = client_id.strip().lower()
    if provider == "gmail" and normalized_id == _OUTLOOK_GOOGLE_CLIENT_ID.lower():
        return "不能使用 Outlook 私有 Google Client ID，请创建本项目自己的 Google OAuth Web 客户端"
    redirect_host = (urlparse(_redirect_uri(provider)).hostname or "").lower()
    if redirect_host == _OUTLOOK_OAUTH_HOST:
        return "不能使用 Outlook 的 OAuth 中转回调，请将回调地址登记为本项目域名"
    return ""


def _browser_config(provider: str) -> dict | None:
    spec = _OAUTH_SPECS.get(provider)
    if not spec:
        return None
    env_id = os.environ.get(spec["client_id_env"], "").strip()
    env_secret = os.environ.get(spec["client_secret_env"], "").strip()
    if env_id or env_secret:
        if env_id and env_secret and not oauth_client_identity_error(provider, env_id):
            return {**spec, "client_id": env_id, "client_secret": env_secret, "source": "environment"}
        return None
    prefix = spec["settings_prefix"]
    stored_id = get_setting(f"{prefix}_oauth_client_id", "").strip()
    stored_secret = decrypt(get_setting(f"{prefix}_oauth_client_secret_enc", ""))
    if stored_id and stored_secret and not oauth_client_identity_error(provider, stored_id):
        return {**spec, "client_id": stored_id, "client_secret": stored_secret, "source": "settings"}
    return None


def _netease_device_id() -> str:
    """设备标识必须长期稳定，首次使用时生成并持久化。"""
    env_value = os.environ.get("NETEASE_DEVICE_ID", "").strip()
    if env_value:
        return env_value
    stored = get_setting("netease_device_id", "").strip()
    if stored:
        return stored
    generated = "mailhub-" + secrets.token_hex(16)
    set_setting("netease_device_id", generated)
    return generated


def _netease_redirect_uri(provider: str) -> str:
    explicit = os.environ.get(f"NETEASE_{provider.upper()}_REDIRECT_URI", "").strip()
    return explicit or _redirect_uri(provider)


def _netease_config(provider: str) -> dict | None:
    """解析网易 OAuth 配置：只接受部署者自己向网易申请的 appid。

    Outlook 的合作方 appid 和 olmoauth 中转回调一律拒绝，未配置时回退客户端授权密码。
    """
    meta = providers.get(provider)
    if meta is None or meta.oauth != "netease":
        return None
    client_id = os.environ.get("NETEASE_CLIENT_ID", "").strip()
    if not client_id or client_id == _OUTLOOK_NETEASE_APP_ID:
        return None
    device_id = _netease_device_id()
    if not device_id:
        return None
    redirect_uri = _netease_redirect_uri(provider)
    if (urlparse(redirect_uri).hostname or "").lower() == _OUTLOOK_OAUTH_HOST:
        return None
    return {
        "authorize_url": meta.netease_authorize_url,
        "client_id": client_id,
        "device_id": device_id,
        "scope": "imap",
        "redirect_uri": redirect_uri,
    }


def deployment_status() -> dict:
    """部署自检：各登录通道是否可用、回调地址、待重新授权账户。"""
    base = _public_base_url()
    conn = get_conn()
    reauth = [dict(r) for r in conn.execute(
        "SELECT id, provider, email, last_error FROM accounts"
        " WHERE auth_type='oauth' AND oauth_reauth_required=1 ORDER BY id"
    ).fetchall()]
    oauth_total = conn.execute(
        "SELECT COUNT(*) c FROM accounts WHERE auth_type='oauth'"
    ).fetchone()["c"]

    channels = {}
    for key, meta in providers.PROVIDERS.items():
        netease = _netease_config(key)
        methods = auth_methods(key)
        channels[key] = {
            "label": meta.label,
            "methods": [m["type"] for m in methods],
            "oauth_browser": any(m["type"] == providers.OAUTH_BROWSER for m in methods),
            "oauth_device": any(m["type"] == providers.OAUTH_DEVICE for m in methods),
            "callback_url": netease["redirect_uri"] if netease else _redirect_uri(key),
            "requires_vendor_approval": meta.oauth == "netease",
        }

    checks = []

    def check(name: str, ok: bool, detail: str = "", optional: bool = False):
        checks.append({"name": name, "ok": bool(ok), "detail": detail, "optional": optional})

    local_dev = base.startswith("http://127.0.0.1") or base.startswith("http://localhost")
    check("公开地址使用 HTTPS", base.startswith("https://") or local_dev,
          base if base.startswith("https://") else f"{base}（本地开发地址；生产环境必须是 HTTPS）")
    netease_ready = [key for key in providers.netease_keys() if _netease_config(key)]
    check(
        "网易 OAuth 通道",
        bool(netease_ready),
        ("已启用品牌: " + ", ".join(netease_ready)) if netease_ready
        else "未配置网易批准的自有 appid，网易将使用客户端授权密码",
        optional=True,
    )
    check("Gmail OAuth 已配置", _browser_config("gmail") is not None,
          "未配置时 Gmail 回退应用专用密码", optional=True)
    check("Outlook OAuth 已配置",
          _browser_config("outlook") is not None or bool(_device_client_id()),
          "未配置 Microsoft 客户端时不能新增 Outlook 账户", optional=True)
    check("没有待重新授权的账户", not reauth,
          ", ".join(f"{r['provider']}:{r['email']}" for r in reauth) or "全部有效")
    return {
        "public_url": base,
        "channels": channels,
        "accounts": {"oauth_total": oauth_total, "reauth_required": reauth},
        "checks": checks,
        "ok": all(item["ok"] for item in checks if not item["optional"]),
    }


@router.get("/api/oauth/status")
async def oauth_status():
    return deployment_status()


def browser_config_info(provider: str) -> dict:
    config = _browser_config(provider)
    spec = _OAUTH_SPECS.get(provider)
    if not spec:
        return {"configured": False, "source": "", "client_id": "", "callback_url": ""}
    prefix = spec["settings_prefix"]
    env_id = os.environ.get(spec["client_id_env"], "").strip()
    env_secret = os.environ.get(spec["client_secret_env"], "").strip()
    stored_id = get_setting(f"{prefix}_oauth_client_id", "").strip()
    stored_secret = decrypt(get_setting(f"{prefix}_oauth_client_secret_enc", ""))
    selected_source = "environment" if env_id or env_secret else ("settings" if stored_id or stored_secret else "")
    selected_id = env_id if selected_source == "environment" else stored_id
    return {
        "configured": config is not None,
        "source": selected_source,
        "client_id": selected_id,
        "secret_set": bool(env_secret) if selected_source == "environment" else bool(stored_secret),
        "callback_url": _redirect_uri(provider),
        "configuration_error": oauth_client_identity_error(provider, selected_id),
    }


def _device_client_id() -> str:
    env_id = os.environ.get("MICROSOFT_CLIENT_ID", "").strip()
    if env_id:
        return env_id
    if os.environ.get("MICROSOFT_CLIENT_SECRET", "").strip():
        return ""
    return get_setting("microsoft_oauth_client_id", "").strip()


def oauth_available(provider: str) -> dict:
    """部署者是否为该服务商配置了 OAuth 客户端：{"browser": bool, "device": bool}。"""
    meta = providers.get(provider)
    if meta is None or not meta.oauth:
        return {"browser": False, "device": False}
    if meta.oauth == "netease":
        return {"browser": _netease_config(provider) is not None, "device": False}
    return {
        "browser": _browser_config(provider) is not None,
        "device": meta.device_flow and bool(_device_client_id()),
    }


def auth_methods(provider: str) -> list[dict]:
    """当前部署下该服务商可用的认证方式，按推荐顺序排列（OAuth 优先）。"""
    meta = providers.get(provider)
    if meta is None:
        return []
    available = oauth_available(provider)
    methods: list[dict] = []
    if available["browser"]:
        methods.append({"type": providers.OAUTH_BROWSER, "label": meta.oauth_label})
    if available["device"]:
        methods.append({"type": providers.OAUTH_DEVICE, "label": "用设备码登录"})
    if meta.secret is not None:
        methods.append({
            "type": meta.secret.kind,
            "label": "使用授权码" if meta.secret.kind == providers.APP_PASSWORD else "使用密码",
            "input_label": meta.secret.input_label,
            "setup_url": meta.secret.setup_url,
            "setup_label": meta.secret.setup_label,
            "steps": list(meta.secret.steps),
            "links": [{"label": label, "url": url} for label, url in meta.secret.prereq_links]
                     + ([{"label": meta.secret.setup_label or "打开服务商设置", "url": meta.secret.setup_url}]
                        if meta.secret.setup_url else []),
            "troubleshoot": meta.secret.troubleshoot,
        })
    return methods


def public_providers() -> dict:
    """给前端的服务商列表。只包含公开信息，不含任何客户端密钥。"""
    result = {}
    for key, meta in providers.PROVIDERS.items():
        methods = auth_methods(key)
        unavailable = ""
        if not methods:
            unavailable = ("Outlook 只能通过 Microsoft 登录添加，但本站还没有配置 Microsoft OAuth 客户端"
                           if key == "outlook" else "当前部署没有可用的登录方式")
        result[key] = {
            "label": meta.label,
            "domains": list(meta.domains),
            "host": meta.imap_host,
            "port": meta.imap_port,
            "note": meta.note,
            "methods": methods,
            "oauth": oauth_available(key),
            # 一种 OAuth 方式都没配置时，提示管理员去设置页配置
            "oauth_hint": meta.oauth_missing_hint if meta.oauth and not any(oauth_available(key).values()) else "",
            "unavailable": unavailable,
        }
    return result


def _public_base_url() -> str:
    return os.environ.get("MAILHUB_PUBLIC_URL", _PUBLIC_URL).strip().rstrip("/")


def _redirect_uri(provider: str) -> str:
    env_key = f"{provider.upper()}_REDIRECT_URI"
    return os.environ.get(env_key, "").strip() or f"{_public_base_url()}/api/oauth/{provider}/callback"


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _state_hash(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def _oauth_message(data: dict, default: str) -> str:
    message = data.get("error_description") or data.get("error") or default
    return re.sub(r"[\r\n]+", " ", str(message))[:300]


def _post_token(url: str, payload: dict) -> dict:
    try:
        response = httpx.post(url, data=payload, timeout=20)
        data = response.json()
    except Exception as exc:
        raise OAuthError(f"认证服务暂时不可用: {str(exc)[:160]}") from exc
    if response.status_code >= 400 or data.get("error"):
        code = str(data.get("error", ""))
        raise OAuthError(
            _oauth_message(data, "认证失败"),
            reauth_required=code in {"invalid_grant", "interaction_required", "invalid_token"},
        )
    return data


def exchange_code(provider: str, code: str, verifier: str, redirect_uri: str,
                  client_id: str) -> dict:
    config = _browser_config(provider)
    if not config or config["client_id"] != client_id:
        raise OAuthError("OAuth 客户端配置已变化，请重新发起登录")
    payload = {
        "client_id": client_id,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    if config["client_secret"]:
        payload["client_secret"] = config["client_secret"]
    return _post_token(config["token_url"], payload)


def refresh_provider_token(provider: str, refresh_token: str, client_id: str, scope: str) -> dict:
    if not client_id:
        raise OAuthError("该账户由已停用的旧登录方式创建，请重新登录", reauth_required=True)
    config = _browser_config(provider)
    spec = _OAUTH_SPECS.get(provider)
    token_url = ""
    client_secret = ""
    public_client = False

    if config and config["client_id"] == client_id:
        token_url = config["token_url"]
        client_secret = config["client_secret"]
    elif provider == "outlook" and spec:
        # 仅配置 MICROSOFT_CLIENT_ID（设备码公共客户端流，无 Client Secret）的账户
        # 刷新令牌时不需要也不应发送 client_secret。
        device_id = _device_client_id()
        if not device_id and not config:
            raise OAuthError("该服务商的 OAuth 客户端未配置", reauth_required=True)
        if device_id and device_id == client_id:
            token_url = spec["token_url"]
            public_client = True
        else:
            raise OAuthError("OAuth 客户端配置已变化，请重新登录", reauth_required=True)
    else:
        if not config:
            raise OAuthError("该服务商的 OAuth 客户端未配置", reauth_required=True)
        raise OAuthError("OAuth 客户端配置已变化，请重新登录", reauth_required=True)

    payload = {
        "client_id": client_id,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    if scope and provider == "outlook":
        payload["scope"] = scope
    if client_secret:
        payload["client_secret"] = client_secret
    try:
        return _post_token(token_url, payload)
    except OAuthError as exc:
        # 设备码（公共客户端）签发的 refresh_token 在部署者后续补配了 client_secret 时，
        # Microsoft Entra 会返回 AADSTS700025；此时自动回退为无 secret 的公共客户端刷新。
        if provider == "outlook" and client_secret and not public_client \
                and "aadsts700025" in str(exc).lower():
            fallback_payload = dict(payload)
            fallback_payload.pop("client_secret", None)
            return _post_token(token_url, fallback_payload)
        raise


def probe_connection(account: dict, credential: str):
    """在同一工作线程完成登录、选择收件箱和关闭，避免跨线程操作底层会话。"""
    session = None
    try:
        session = connectors.open_session(account, credential, retry=False)
        session.select_inbox()
    finally:
        if session is not None:
            session.close()


def _cleanup_transactions(conn):
    conn.execute("DELETE FROM oauth_transactions WHERE expires_ts < ?", (time.time(),))


def _create_browser_transaction(data: dict, client_id: str, scope: str,
                                redirect_uri: str, verifier: str) -> tuple[str, str]:
    tx_id = secrets.token_urlsafe(24)
    state = secrets.token_urlsafe(32)
    now = time.time()
    conn = get_conn()
    _cleanup_transactions(conn)
    conn.execute("""INSERT INTO oauth_transactions(
        id, state_hash, provider, flow, email, display_name, color, sync_interval,
        account_id, client_id, scope, redirect_uri, verifier_enc, expires_ts, created_ts, client)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (tx_id, _state_hash(state), data["provider"], "browser", data["email"], data["name"],
         data["color"], data["poll_interval"], data["account_id"], client_id, scope,
         redirect_uri, encrypt(verifier), now + _BROWSER_TTL, now, data.get("client", "web")))
    conn.commit()
    return tx_id, state


def _take_browser_transaction(state: str, provider: str) -> dict:
    """按 state 取出浏览器事务并原子地标记为已消费。"""
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM oauth_transactions WHERE state_hash=? AND provider=? AND flow='browser'",
        (_state_hash(state), provider),
    ).fetchone()
    if not row:
        raise OAuthError("登录状态无效或已使用")
    tx = dict(row)
    # 只有 status='pending' 的事务能被改写，rowcount 为 0 说明已经有人消费过这个 state，
    # 因此同一个 state 并发或重复回调都只可能成功一次。
    # 同时清空 verifier_enc：事务消费后 PKCE verifier 不再有用，没必要在库里留到过期；
    # 调用方用的是上面更新前读出的 tx，换取令牌时仍能拿到 verifier。
    consumed = conn.execute(
        "UPDATE oauth_transactions SET status='consumed', verifier_enc=''"
        " WHERE id=? AND status='pending'",
        (tx["id"],),
    ).rowcount
    conn.commit()
    if not consumed:
        raise OAuthError("登录状态无效或已使用")
    if tx["expires_ts"] < time.time():
        raise OAuthError("登录状态已过期，请重新发起登录")
    return tx


def _finish_browser_transaction(tx: dict | None, *, ok: bool, account_id: int = 0,
                                message: str = ""):
    """把登录结果写回事务，供 App 轮询。

    tx 为 None 表示这次请求没能消费事务（state 无效/已使用），此时不写结果，
    否则重放的回调会覆盖第一次的真实结果。写结果失败只影响 App 轮询，
    不能影响返回给浏览器的页面。
    """
    if not tx:
        return
    try:
        conn = get_conn()
        if ok:
            conn.execute(
                "UPDATE oauth_transactions SET status='done', result_account_id=?,"
                " result_message='' WHERE id=?",
                (int(account_id or 0), tx["id"]),
            )
        else:
            conn.execute(
                "UPDATE oauth_transactions SET status='failed', result_message=? WHERE id=?",
                (str(message)[:300], tx["id"]),
            )
        conn.commit()
    except Exception:
        # 结果没写进去时 App 只会看到事务停在 consumed，页面与外层返回不受影响
        pass


def _transaction_headers(tx: dict | None) -> dict[str, str]:
    """把事务 id 和客户端类型放进错误响应头，回调页据此给 App 显示返回链接。

    只有事务 id，不含任何令牌、verifier 或 state。
    """
    if not tx:
        return {}
    return {
        "X-MailHub-OAuth-Tx": str(tx["id"]),
        "X-MailHub-OAuth-Client": str(tx.get("client") or "web"),
    }


def _store_device_transaction(data: dict, device: dict, client_id: str, scope: str) -> str:
    tx_id = secrets.token_urlsafe(24)
    now = time.time()
    interval = max(5, int(device.get("interval", 5)))
    expires = min(1800, max(60, int(device.get("expires_in", 900))))
    conn = get_conn()
    _cleanup_transactions(conn)
    conn.execute("""INSERT INTO oauth_transactions(
        id, provider, flow, email, display_name, color, sync_interval, account_id,
        client_id, scope, device_code_enc, expires_ts, next_poll_ts, oauth_interval, created_ts)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (tx_id, "outlook", "device", data["email"], data["name"], data["color"],
         data["poll_interval"], data["account_id"], client_id, scope,
         encrypt(device["device_code"]), now + expires, now + interval, interval, now))
    conn.commit()
    return tx_id


def _oauth_probe_account(provider: str, email_addr: str) -> dict:
    """OAuth 登录后先用这个账户配置实测 IMAP，再入库。"""
    meta = providers.get(provider)
    return {
        "provider": provider,
        "auth_type": "oauth",
        "imap_host": meta.host_for("oauth"),
        "imap_port": meta.imap_port,
        "email": email_addr,
    }


def _upsert_oauth_account(tx: dict, token_data: dict) -> int:
    provider = tx["provider"]
    meta = providers.get(provider)
    conn = get_conn()
    row = None
    if int(tx.get("account_id") or 0):
        row = conn.execute("SELECT * FROM accounts WHERE id=?", (tx["account_id"],)).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM accounts WHERE provider=? AND lower(email)=lower(?) ORDER BY id LIMIT 1",
            (provider, tx["email"]),
        ).fetchone()
    refresh = token_data.get("refresh_token", "")
    if not refresh and row is not None:
        refresh = decrypt(row["oauth_refresh_enc"])
    if not refresh:
        raise OAuthError("服务商未返回长期登录凭据，请重新登录并允许离线访问")
    access = token_data.get("access_token", "")
    if not access:
        raise OAuthError("服务商未返回访问令牌")
    expires = time.time() + max(60, int(token_data.get("expires_in", 3600)))
    common_values = (
        tx["display_name"] or tx["email"], provider, tx["email"], meta.host_for("oauth"),
        meta.imap_port,
        encrypt(refresh), encrypt(access), expires, tx["client_id"], tx["scope"],
        int(tx["sync_interval"]), tx["color"],
    )
    if row is None:
        cur = conn.execute("""INSERT INTO accounts(
            name, provider, email, imap_host, imap_port, auth_type, secret_enc,
            oauth_refresh_enc, oauth_access_enc, oauth_expires, oauth_client_id, oauth_scope,
            oauth_reauth_required, poll_interval, color, enabled, last_error, created_ts)
            VALUES(?,?,?,?,?,'oauth','',?,?,?,?,?,0,?,?,1,'',?)""",
            common_values + (time.time(),))
        account_id = cur.lastrowid
    else:
        account_id = row["id"]
        conn.execute("""UPDATE accounts SET
            name=?, provider=?, email=?, imap_host=?, imap_port=?, auth_type='oauth', secret_enc='',
            oauth_refresh_enc=?, oauth_access_enc=?, oauth_expires=?, oauth_client_id=?, oauth_scope=?,
            oauth_reauth_required=0, poll_interval=?, color=?, enabled=1, last_error=''
            WHERE id=?""", common_values + (account_id,))
    conn.commit()
    import imap_idle
    import sync
    sync.engine.trigger(account_id)
    imap_idle.manager.reconcile()
    return account_id


def _refresh_lock(account_id: int) -> threading.Lock:
    with _refresh_locks_guard:
        return _refresh_locks.setdefault(account_id, threading.Lock())


def _mark_reauth_required(account_id: int, message: str):
    conn = get_conn()
    conn.execute(
        "UPDATE accounts SET oauth_reauth_required=1, last_error=? WHERE id=?",
        (message[:200], account_id),
    )
    conn.commit()


def _refresh_account_token(current: dict, refresh_token: str) -> dict:
    if current["provider"] in providers.netease_keys():
        raise OAuthError("网易邮箱授权已到期，请重新登录", reauth_required=True)
    return refresh_provider_token(
        current["provider"],
        refresh_token,
        current.get("oauth_client_id", ""),
        current.get("oauth_scope", ""),
    )


def _save_refreshed_token(account_id: int, refresh_token: str, data: dict) -> str:
    access_token = data.get("access_token", "")
    if not access_token:
        raise OAuthError("刷新响应缺少访问令牌")
    conn = get_conn()
    conn.execute(
        """UPDATE accounts SET oauth_access_enc=?, oauth_refresh_enc=?, oauth_expires=?,
           oauth_reauth_required=0, last_error='' WHERE id=?""",
        (
            encrypt(access_token),
            encrypt(data.get("refresh_token", refresh_token)),
            time.time() + max(60, int(data.get("expires_in", 3600))),
            account_id,
        ),
    )
    conn.commit()
    return access_token


def resolve_oauth_access_token(account: dict) -> str:
    """返回可用 access token；同一账户只允许一个线程刷新。"""
    account_id = int(account["id"])
    with _refresh_lock(account_id):
        row = get_conn().execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not row:
            raise OAuthError("账户不存在")
        current = dict(row)
        cached = decrypt(current["oauth_access_enc"])
        if current["oauth_expires"] - 120 > time.time() and cached:
            return cached
        refresh_token = decrypt(current["oauth_refresh_enc"])
        if not refresh_token:
            message = "OAuth 凭据缺失，请重新登录"
            _mark_reauth_required(account_id, message)
            raise OAuthError(message, reauth_required=True)
        try:
            data = _refresh_account_token(current, refresh_token)
        except OAuthError as exc:
            if exc.reauth_required:
                _mark_reauth_required(account_id, str(exc))
            raise
        return _save_refreshed_token(account_id, refresh_token, data)


def _fragment_capture_page(provider: str, message: str = "") -> HTMLResponse:
    """NetEase 用 responseType=token，令牌只出现在 URL fragment 里。

    浏览器不会把 fragment 发给服务器，所以回调页先渲染这段脚本，由前端把
    fragment 参数 POST 回 /api/oauth/{provider}/fragment，再通知打开它的窗口。
    """
    endpoint = f"/api/oauth/{provider}/fragment"
    hint = html.escape(message or "正在读取网易返回的登录结果…")
    body = (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        f"<title>网易邮箱登录</title><body><p id=\"msg\">{hint}</p><script>\n"
        "const ENDPOINT=" + json.dumps(endpoint) + ";\n"
        "const raw = location.hash.startsWith('#') ? location.hash.slice(1) : '';\n"
        "const params = new URLSearchParams(raw);\n"
        "const query = new URLSearchParams(location.search);\n"
        "const payload = {\n"
        "  state: params.get('state') || query.get('state') || '',\n"
        "  uid: params.get('uid') || params.get('username') || '',\n"
        "  access_token: params.get('accessToken') || params.get('access_token') || '',\n"
        "  error: params.get('error') || '',\n"
        "  error_description: params.get('error_description') || ''\n"
        "};\n"
        "history.replaceState(null, '', location.pathname);\n"
        "const backLink = (client, tx) => {\n"
        "  if (client !== 'android' || !tx) return;\n"
        "  const p = document.createElement('p');\n"
        "  const a = document.createElement('a');\n"
        "  a.href = 'mailhub://oauth/done?tx=' + encodeURIComponent(tx);\n"
        "  a.textContent = '返回 MailHub';\n"
        "  p.appendChild(a);\n"
        "  document.body.appendChild(p);\n"
        "};\n"
        "const done = (result) => {\n"
        "  document.getElementById('msg').textContent = result.ok\n"
        "    ? '登录成功，窗口可关闭' : (result.message || '邮箱登录失败');\n"
        "  backLink(result.client, result.tx);\n"
        "  // 网页弹窗只看 ok/message/account_id，tx 与 client 不往外传\n"
        "  const out = {type: 'mailhub-oauth', ok: result.ok, message: result.message};\n"
        "  if (result.account_id) out.account_id = result.account_id;\n"
        "  if (window.opener) window.opener.postMessage(out, location.origin);\n"
        "  setTimeout(() => window.close(), result.ok ? 300 : 2500);\n"
        "};\n"
        "if (!payload.state && !payload.access_token && !payload.error) {\n"
        "  done({ok: false, message: '登录回调缺少 state 或令牌'});\n"
        "} else {\n"
        "  fetch(ENDPOINT, {\n"
        "    method: 'POST', credentials: 'same-origin',\n"
        "    headers: {'Content-Type': 'application/json'},\n"
        "    body: JSON.stringify(payload)\n"
        "  }).then(async (response) => {\n"
        "    const data = await response.json().catch(() => ({}));\n"
        "    // 失败响应只有 detail，事务 id 与客户端类型放在响应头里\n"
        "    const tx = data.tx || response.headers.get('X-MailHub-OAuth-Tx') || '';\n"
        "    const client = data.client || response.headers.get('X-MailHub-OAuth-Client') || '';\n"
        "    if (!response.ok) {\n"
        "      return {ok: false, message: data.detail || '邮箱登录失败', tx, client};\n"
        "    }\n"
        "    return data;\n"
        "  }).then(done).catch(() => done({ok: false, message: '网络错误，无法完成登录'}));\n"
        "}\n"
        "</script></body></html>"
    )
    return HTMLResponse(body, headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": (
            "default-src 'none'; script-src 'unsafe-inline'; connect-src 'self'"
        ),
        "Referrer-Policy": "no-referrer",
    })


def _mailhub_return_link(client: str, tx_id: str) -> str:
    """安卓客户端用 Custom Tabs 打开授权页，那里没有 window.opener，只能靠这个链接回 App。

    链接里只有事务 id（App 拿它轮询结果），不带任何令牌；事务 id 先做 URL 编码，
    再做 HTML 转义，避免拼进 href 时改变链接语义。
    """
    if client != "android" or not tx_id:
        return ""
    target = "mailhub://oauth/done?tx=" + quote(tx_id, safe="")
    return f'<p><a href="{html.escape(target, quote=True)}">返回 MailHub</a></p>'


def _callback_html(payload: dict, *, client: str = "", tx_id: str = "") -> HTMLResponse:
    safe_payload = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")
    title = "登录成功" if payload.get("ok") else "登录失败"
    detail = html.escape(str(payload.get("message", "窗口可关闭")))
    # CSP 的 default-src 不约束 <a> 的顶层导航，安卓返回链接无需额外放开策略
    back_link = _mailhub_return_link(client, tx_id)
    body = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>{title}</title><body><p>{detail}</p>{back_link}<script>
const payload={safe_payload};
history.replaceState(null,"",location.pathname);
if(window.opener) window.opener.postMessage(payload, window.location.origin);
setTimeout(()=>window.close(), payload.ok ? 300 : 2500);
</script></body></html>"""
    return HTMLResponse(body, headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'",
        "Referrer-Policy": "no-referrer",
    })


@router.get("/api/oauth/providers")
async def list_providers():
    return {"providers": public_providers()}


@router.post("/api/oauth/start")
async def oauth_start(body: OAuthStartBody):
    data = _normalize_start(body)
    if data["provider"] in providers.netease_keys():
        return _netease_oauth_start(data)
    config = _browser_config(data["provider"])
    if not config:
        raise HTTPException(status_code=503, detail="该服务商尚未配置网页 OAuth 登录")
    verifier, challenge = _pkce_pair()
    redirect_uri = _redirect_uri(data["provider"])
    tx_id, state = _create_browser_transaction(
        data, config["client_id"], config["scope"], redirect_uri, verifier,
    )
    params = {
        "client_id": config["client_id"],
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": config["scope"],
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "login_hint": data["email"],
        "prompt": config["prompt"],
    }
    if data["provider"] == "gmail":
        params.update({"access_type": "offline", "include_granted_scopes": "true"})
    return {
        "ok": True,
        "transaction_id": tx_id,
        "authorization_url": f"{config['authorize_url']}?{urlencode(params)}",
        "expires_in": _BROWSER_TTL,
    }


def _netease_oauth_start(data: dict) -> dict:
    config = _netease_config(data["provider"])
    if not config:
        raise HTTPException(status_code=503, detail="网易合作方 OAuth 客户端尚未配置")
    tx_id, state = _create_browser_transaction(
        data, config["client_id"], config["scope"], config["redirect_uri"], "",
    )
    params = {
        "uid": data["email"],
        "appid": config["client_id"],
        "device_id": config["device_id"],
        "scope": config["scope"],
        "responseType": "token",
        "redirectUrl": config["redirect_uri"],
        "state": state,
    }
    return {
        "ok": True,
        "transaction_id": tx_id,
        "authorization_url": f"{config['authorize_url']}?{urlencode(params)}",
        "expires_in": _BROWSER_TTL,
    }


def _complete_netease_login(provider: str, tx: dict, uid: str, token: str) -> int:
    """按 NetEaseAuthDelegate 的顺序校验 uid、state 绑定和令牌，再建账户。"""
    config = _netease_config(provider)
    if not config or config["client_id"] != tx["client_id"]:
        raise OAuthError("网易 OAuth 客户端配置已变化，请重新发起登录")
    if uid.strip().lower() != tx["email"]:
        raise OAuthError("网易返回的邮箱地址与登录账户不一致")
    if not token:
        raise OAuthError("网易未返回邮箱访问令牌")
    probe_connection(_oauth_probe_account(provider, tx["email"]), token)
    # APK 把同一个 token 同时当作 access/refresh，并写入 3650 天有效期。
    return _upsert_oauth_account(tx, {
        "access_token": token,
        "refresh_token": token,
        "expires_in": _NETEASE_TOKEN_TTL,
    })


@router.get("/api/oauth/{provider}/callback")
async def oauth_callback(provider: str, state: str = "", code: str = "",
                         error: str = "", error_description: str = "", uid: str = "",
                         access_token: str = "", accessToken: str = ""):
    provider = provider.strip().lower()
    # APK 读的是 accessToken（驼峰），这里同时接受两种写法，避免令牌被静默丢弃。
    netease_token = (access_token or accessToken or "").strip()
    tx = None
    try:
        is_netease = provider in providers.netease_keys()
        if provider not in _OAUTH_SPECS and not is_netease:
            raise OAuthError("无效的 OAuth 回调")
        if is_netease and not (code or netease_token or error):
            # 隐式 flow：令牌只在 fragment 里，交给回调页读出来再提交。
            return _fragment_capture_page(provider)
        if not state:
            raise OAuthError("无效的 OAuth 回调")
        tx = _take_browser_transaction(state, provider)
        if error:
            raise OAuthError(error_description or error)
        if is_netease:
            account_id = await asyncio.to_thread(
                _complete_netease_login, provider, tx, uid, netease_token,
            )
        else:
            if not code:
                raise OAuthError("服务商未返回授权码")
            verifier = decrypt(tx["verifier_enc"])
            if not verifier:
                raise OAuthError("登录校验凭据已损坏，请重新发起登录")
            token_data = await asyncio.to_thread(
                exchange_code, provider, code, verifier, tx["redirect_uri"], tx["client_id"],
            )
            probe = _oauth_probe_account(provider, tx["email"])
            await asyncio.to_thread(probe_connection, probe, token_data["access_token"])
            account_id = await asyncio.to_thread(_upsert_oauth_account, tx, token_data)
        _finish_browser_transaction(tx, ok=True, account_id=account_id)
        return _callback_html({
            "type": "mailhub-oauth",
            "ok": True,
            "account_id": account_id,
            "message": "邮箱登录成功",
        }, client=(tx.get("client") or "web"), tx_id=tx["id"])
    except Exception as exc:
        message = str(exc)[:240]
        _finish_browser_transaction(tx, ok=False, message=message)
        return _callback_html({
            "type": "mailhub-oauth",
            "ok": False,
            "message": message,
        }, client=(tx or {}).get("client", ""), tx_id=(tx or {}).get("id", ""))


class FragmentCallbackBody(BaseModel):
    state: str = ""
    uid: str = ""
    access_token: str = ""
    accessToken: str = ""
    error: str = ""
    error_description: str = ""


@router.post("/api/oauth/{provider}/fragment")
async def oauth_fragment_callback(provider: str, body: FragmentCallbackBody):
    """接收回调页从 URL fragment 里读出的网易令牌（implicit flow）。"""
    provider = provider.strip().lower()
    if provider not in providers.netease_keys():
        raise HTTPException(status_code=404, detail="该服务商不使用片段回调")
    token = (body.access_token or body.accessToken or "").strip()
    tx = None
    try:
        if not body.state:
            raise OAuthError("登录状态无效或已使用")
        tx = _take_browser_transaction(body.state, provider)
        if body.error:
            raise OAuthError(body.error_description or body.error)
        account_id = await asyncio.to_thread(
            _complete_netease_login, provider, tx, body.uid, token,
        )
    except OAuthError as exc:
        message = str(exc)[:240]
        _finish_browser_transaction(tx, ok=False, message=message)
        raise HTTPException(status_code=400, detail=message,
                            headers=_transaction_headers(tx)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        message = f"邮箱身份验证失败: {str(exc)[:180]}"
        _finish_browser_transaction(tx, ok=False, message=message)
        raise HTTPException(
            status_code=400,
            detail=message,
            headers=_transaction_headers(tx),
        ) from exc
    _finish_browser_transaction(tx, ok=True, account_id=account_id)
    return {
        "ok": True,
        "account_id": account_id,
        "message": "邮箱登录成功",
        # App 轮询与返回链接只需要事务 id 和客户端类型
        "tx": tx["id"],
        "client": tx.get("client") or "web",
    }


# App 用 Bearer 轮询登录结果：只返回状态与账户 id，绝不返回任何凭据字段。
@router.get("/api/oauth/transactions/{tx_id}")
async def oauth_transaction_status(tx_id: str):
    conn = get_conn()
    row = conn.execute(
        """SELECT id, provider, status, result_account_id, result_message, expires_ts
           FROM oauth_transactions WHERE id=?""",
        (tx_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="登录事务不存在或已过期")
    status = str(row["status"] or "pending")
    expires_ts = float(row["expires_ts"] or 0)
    if status in ("pending", "consumed") and expires_ts < time.time():
        status = "expired"
    return {
        "id": row["id"],
        "provider": row["provider"],
        "status": status,
        "account_id": int(row["result_account_id"] or 0),
        "message": row["result_message"] or "",
        "expires_ts": expires_ts,
    }


@router.post("/api/oauth/outlook/device/start")
async def outlook_device_start(body: OAuthStartBody):
    data = _normalize_start(body, "outlook")
    client_id = _device_client_id()
    if not client_id:
        raise HTTPException(status_code=503, detail="Microsoft OAuth 客户端未配置")
    spec = _OAUTH_SPECS["outlook"]
    try:
        response = await asyncio.to_thread(
            httpx.post,
            spec["device_url"],
            data={
                "client_id": client_id,
                "scope": spec["scope"],
            },
            timeout=20,
        )
        device = response.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"请求 Microsoft 登录失败: {str(exc)[:160]}") from exc
    if response.status_code >= 400 or device.get("error"):
        raise HTTPException(status_code=502, detail=_oauth_message(device, "请求 Microsoft 登录失败"))
    tx_id = _store_device_transaction(data, device, client_id, spec["scope"])
    return {
        "ok": True,
        "transaction_id": tx_id,
        "user_code": device["user_code"],
        "verification_uri": device.get("verification_uri", "https://microsoft.com/devicelogin"),
        "verification_uri_complete": device.get("verification_uri_complete", ""),
        "interval": max(5, int(device.get("interval", 5))),
        "expires_in": min(1800, max(60, int(device.get("expires_in", 900)))),
    }


def _delete_transaction(transaction_id: str):
    conn = get_conn()
    conn.execute("DELETE FROM oauth_transactions WHERE id=?", (transaction_id,))
    conn.commit()


def _load_device_transaction(transaction_id: str) -> tuple[dict, dict | None]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM oauth_transactions WHERE id=? AND provider='outlook' AND flow='device'",
        (transaction_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="登录事务不存在或已完成")
    tx = dict(row)
    now = time.time()
    if tx["expires_ts"] < now:
        _delete_transaction(tx["id"])
        raise HTTPException(status_code=400, detail="登录已过期，请重新发起")
    if tx["next_poll_ts"] > now:
        return tx, {"pending": True, "interval": max(1, int(tx["next_poll_ts"] - now))}
    interval = max(5, int(tx["oauth_interval"] or 5))
    conn.execute("UPDATE oauth_transactions SET next_poll_ts=? WHERE id=?", (now + interval, tx["id"]))
    conn.commit()
    return tx, None


def _request_device_token(tx: dict) -> dict:
    device_code = decrypt(tx["device_code_enc"])
    if not device_code:
        raise HTTPException(status_code=400, detail="登录事务凭据已损坏")
    spec = _OAUTH_SPECS["outlook"]
    try:
        response = httpx.post(spec["token_url"], data={
            "client_id": tx["client_id"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": device_code,
        }, timeout=20)
        token_data = response.json()
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"查询 Microsoft 登录状态失败: {str(exc)[:160]}",
        ) from exc
    token_data["_http_status"] = response.status_code
    return token_data


def _device_token_result(tx: dict, token_data: dict) -> dict | None:
    code = token_data.get("error", "")
    interval = max(5, int(tx["oauth_interval"] or 5))
    if code not in {"authorization_pending", "slow_down"}:
        if token_data.pop("_http_status", 200) >= 400 or code:
            _delete_transaction(tx["id"])
            raise HTTPException(
                status_code=400,
                detail=_oauth_message(token_data, "Microsoft 登录失败"),
            )
        return None
    if code == "slow_down":
        interval += 5
        conn = get_conn()
        conn.execute(
            "UPDATE oauth_transactions SET oauth_interval=?, next_poll_ts=? WHERE id=?",
            (interval, time.time() + interval, tx["id"]),
        )
        conn.commit()
    return {"pending": True, "interval": interval}


@router.post("/api/oauth/outlook/device/poll")
async def outlook_device_poll(body: DevicePollBody):
    tx, pending = _load_device_transaction(body.transaction_id)
    if pending:
        return pending
    token_data = await asyncio.to_thread(_request_device_token, tx)
    pending = _device_token_result(tx, token_data)
    if pending:
        return pending
    _delete_transaction(tx["id"])
    probe = _oauth_probe_account("outlook", tx["email"])
    try:
        await asyncio.to_thread(probe_connection, probe, token_data["access_token"])
        account_id = await asyncio.to_thread(_upsert_oauth_account, tx, token_data)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"邮箱身份验证失败: {str(exc)[:180]}") from exc
    return {"ok": True, "id": account_id}
