"""MailHub 邮箱管理中心 —— FastAPI 主应用
聚合多邮箱（IMAP）+ 规则/AI 分类 + 验证码看板 + 每日摘要
仅监听 127.0.0.1，经 nginx 反向代理对外提供 HTTPS
"""
import asyncio
import ipaddress
import json
import logging
import os
import re
import secrets as pysecrets
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

import ai
import billing
import connectors
import data_portability
import governance
import imap_idle
import mail_client
import message_ops
import notify
import oauth_auth
import policy
import providers
import rules as rules_mod
import settings_schema
import sync
import unsubscribe
from db import (audit, get_conn, get_setting, init_db, remove_external_api_settings,
                set_setting)
import db
import sessions
from security import (decrypt, encrypt, hash_password, rotate_encrypted_values,
                      verify_password)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COOKIE_NAME = "mailhub_session"
API_VERSION = 1          # 移动端据此判断接口能力，见 /api/meta

# 登录失败限流：按来源 IP 指数退避，另有全局上限（见 sessions.LoginThrottle）
login_throttle = sessions.LoginThrottle()


def _initial_password_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db.DB_PATH)), "initial-admin-password.txt")


def _write_initial_password(password: str) -> str:
    """首次启动生成的管理密码写入数据目录下的 0600 文件，日志里只出现文件路径。"""
    path = _initial_password_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(password + "\n")
    return path


def _remove_initial_password_file():
    try:
        os.remove(_initial_password_path())
    except FileNotFoundError:
        pass


def _setup_logging():
    """mailhub.* 的 INFO 日志（如账单定级理由）输出到标准错误，由 systemd 收进 journal。"""
    logger = logging.getLogger("mailhub")
    if logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _setup_logging()
    init_db()
    oauth_auth.init_oauth_db()
    # 旧版本把 Bark 地址和 Telegram Token 明文存在 settings 里，先迁到加密键
    notify.migrate_plaintext_settings()
    # 用旧密钥（MAILHUB_SECRET_PREVIOUS）或旧派生方式加密的凭据改为当前密钥加密
    rotate_encrypted_values(get_conn())
    # 首次启动生成随机管理密码。密码只写进数据目录下的 0600 文件，不进日志；
    # 用户在设置里改密码后该文件会被删除。
    if not get_setting("admin_hash"):
        pwd = pysecrets.token_urlsafe(12)
        set_setting("admin_hash", hash_password(pwd))
        path = _write_initial_password(pwd)
        print(f"[MailHub] 已生成初始管理密码，保存在 {path}（仅文件所有者可读）", flush=True)
    # 旧版外部取码 API 已移除：清掉它留下的令牌和别名基座设置
    remove_external_api_settings()
    # 账单分级升级回填：先修正只有「浏览器查看」占位的正文，再补模板键和等级（不调用 AI）
    sync.backfill_readable_bodies()
    governance.backfill_template_keys(get_conn())
    governance.retier_bills(get_conn(), only_missing=True)
    sync.engine.start()
    await asyncio.to_thread(imap_idle.manager.start)
    yield
    await asyncio.to_thread(imap_idle.manager.stop_all)
    sync.engine.stop()


app = FastAPI(title="MailHub", lifespan=lifespan, docs_url=None, redoc_url=None)
app.include_router(oauth_auth.router)


# ---------- 鉴权 ----------

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# 对所有响应生效、几乎不会影响页面的安全头；页面自己设置过的同名头不覆盖
_BASE_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    # 2026-11 起由 Report-Only 升级为强制策略。前端已无内联脚本/内联事件处理器，
    # style 仍允许 unsafe-inline（大量模板用到了 style 属性）。img-src 保留 https：
    # 邮件详情 iframe 默认仍由自身的 meta CSP 拦截外链图片，只有用户点「仍要加载」才放行。
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: https:; font-src 'self'; connect-src 'self'; frame-src 'self'; "
        "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    ),
}


def _is_same_origin(request: Request) -> bool:
    """CSRF 防护：会改变状态的请求必须来自本站页面。

    浏览器对跨站的 POST/PUT/DELETE 一定会带 Origin；没有 Origin 时再看
    Sec-Fetch-Site。两者都没有的是 curl 等非浏览器客户端，不受 CSRF 影响。
    """
    origin = request.headers.get("origin")
    if origin is None:
        return request.headers.get("sec-fetch-site") in (None, "same-origin", "none")
    if origin == "null":
        return False
    netloc = urlparse(origin).netloc.lower()
    allowed = {request.headers.get("host", "").lower(),
               urlparse(oauth_auth._public_base_url()).netloc.lower()}
    return bool(netloc) and netloc in allowed


def _request_token(request: Request | None) -> tuple[str | None, str]:
    if not request:
        return None, ""
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token, "bearer"
    cookie_token = request.cookies.get(COOKIE_NAME)
    if cookie_token:
        return cookie_token, "cookie"
    return None, ""


# OAuth 回调免会话白名单：只有这两条路径，provider 限定 [a-z0-9_]+ 且整段精确匹配，
# 方法也必须分别是 GET / POST。不能放宽成 /api/oauth/ 前缀，否则会把 /api/oauth/start、
# /api/oauth/providers 这类需要登录的接口一起放行。
_OAUTH_CALLBACK_ROUTES = (
    ("GET", re.compile(r"/api/oauth/[a-z0-9_]+/callback")),
    ("POST", re.compile(r"/api/oauth/[a-z0-9_]+/fragment")),
)
# 免会话的依据：这两个端点既不读 cookie 也不读 Bearer，只按 /api/oauth/start 生成的 state
# 定位事务。state 是 32 字节随机数，数据库里只存它的 SHA-256，10 分钟过期且只能消费一次；
# 而 /api/oauth/start 本身需要登录，所以拿不到会话的 Custom Tabs 也只能完成自己发起的那次登录。
# CSRF 校验对这些端点不变：fragment 的 POST 由 MailHub 自己的回调页同源发起，Origin 能通过。


def _is_session_exempt(method: str, path: str) -> bool:
    """判断请求是否免会话：登录、健康检查，以及上面两条 OAuth 回调端点。"""
    if path in ("/api/login", "/api/health"):
        return True
    # 用 fullmatch 而不是 match：Python 正则的 $ 允许在结尾换行符之前匹配，
    # 那样 "/api/oauth/gmail/callback\n" 也会被当成免会话路径。
    return any(method == verb and pattern.fullmatch(path) for verb, pattern in _OAUTH_CALLBACK_ROUTES)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    token, source = _request_token(request)
    if path.startswith("/api/") and request.method in _UNSAFE_METHODS:
        skip_csrf = (path != "/api/login" and source == "bearer" and COOKIE_NAME not in request.cookies)
        if not skip_csrf and not _is_same_origin(request):
            return JSONResponse({"detail": "跨站请求已拒绝"}, status_code=403)
    if path.startswith("/api/") and not _is_session_exempt(request.method, path):
        if not sessions.verify_session(token):
            return JSONResponse({"detail": "未登录"}, status_code=401)
    return await call_next(request)


# 最后注册的中间件在最外层，401/403 等提前返回的响应也会带上安全头
@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    for name, value in _BASE_SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


def _client_ip(request: Request | None) -> str:
    # uvicorn 以 --proxy-headers --forwarded-allow-ips=127.0.0.1 运行，
    # 这里拿到的已经是 nginx 转发的真实来源地址
    return (request.client.host if request and request.client else "") or "unknown"


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PRIVATE_HOST_SUFFIXES = (".localhost", ".local", ".lan", ".home", ".internal")


def _is_private_host(host: str) -> bool:
    """本机或私有网段主机名：仅这些主机允许在明文 HTTP 下使用非 Secure Cookie。"""
    name = (host or "").strip().lower().strip("[]").rstrip(".")
    if not name:
        return False
    if name in _LOOPBACK_HOSTS or name.endswith(_PRIVATE_HOST_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return False
    return bool(ip.is_loopback or ip.is_private or ip.is_link_local)


def _use_secure_cookie(request: Request | None = None) -> bool:
    """HTTPS 与反向代理 HTTPS 下强制 secure=True；仅本机/内网明文 HTTP 调试放行。

    不读取客户端可伪造的 ``X-Forwarded-Proto``：生产部署由 uvicorn 的
    ``--proxy-headers --forwarded-allow-ips=127.0.0.1`` 在可信代理场景下把
    该头转成 ``request.url.scheme``；直接信任请求头会让任意客户端把 HTTPS
    会话的 Cookie 降级成非 Secure。
    """
    if request is None:
        return True
    if oauth_auth._public_base_url().lower().startswith("https://"):
        return True
    if (request.url.scheme or "").lower() == "https":
        return True
    # 明文 HTTP：只有本机/私有网段才允许非 Secure，公网 HTTP 一律按 Secure 处理
    host = request.url.hostname or ""
    return not _is_private_host(host)


def _set_session_cookie(response: Response, token: str, request: Request | None = None):
    response.set_cookie(
        COOKIE_NAME, token, max_age=sessions.SESSION_TTL,
        httponly=True, secure=_use_secure_cookie(request), samesite="lax",
    )


class LoginBody(BaseModel):
    password: str
    client: str = "web"
    device_name: str = ""


def _token_payload(token: str) -> dict:
    """按令牌生成移动端需要的会话信息：登录、退出所有设备、改密码三处共用。"""
    info = sessions.describe(token)
    expires_ts = info["expires_ts"] if info else time.time() + sessions.SESSION_TTL
    return {
        "token": token,
        "session_id": sessions.session_id(token),
        "expires_ts": expires_ts,
    }


@app.post("/api/login")
async def login(body: LoginBody, request: Request, response: Response):
    # 先校验客户端类型：400 不计入限流
    client_type = (body.client or "web").strip().lower()
    if client_type not in ("web", "android"):
        raise HTTPException(status_code=400, detail="不支持的客户端类型")
    ip = _client_ip(request)
    # begin 在锁内完成「算等待时间 + 占用进行中名额」，并发请求无法抢在失败记录之前通过
    wait = login_throttle.begin(ip)
    if wait:
        raise HTTPException(status_code=429, detail=f"尝试过多，请 {-(-wait // 60)} 分钟后再试",
                            headers={"Retry-After": str(wait)})
    ok = False
    try:
        ok = await asyncio.to_thread(verify_password, body.password, get_setting("admin_hash"))
    finally:
        # 无论成功、失败还是异常都要释放名额，否则该 IP 会永久卡在限流里
        login_throttle.finish(ip, ok)
    if not ok:
        raise HTTPException(status_code=401, detail="密码错误")

    label = (body.device_name or "").strip()[:60]
    if client_type == "web":
        token = sessions.create_session(client="web", label=label)
        _set_session_cookie(response, token, request)
        return {"ok": True}
    else:
        token = sessions.create_session(client="android", label=label)
        return {"ok": True, **_token_payload(token)}


@app.post("/api/logout")
async def logout(request: Request, response: Response):
    """只吊销当前设备的会话。"""
    token, source = _request_token(request)
    if token:
        sessions.revoke_session(token)
    if source == "cookie":
        response.delete_cookie(COOKIE_NAME)
    return {"ok": True}


@app.post("/api/sessions/revoke-all")
async def revoke_all_sessions(response: Response, request: Request = None):
    """退出所有设备：吊销全部会话，再给当前设备签发一个新会话。"""
    token, source = _request_token(request)
    orig_client, orig_label = "web", ""
    info = sessions.describe(token)
    if info:
        orig_client = info["client"]
        orig_label = info["label"]
    count = sessions.revoke_all_sessions()
    if source == "bearer":
        new_token = sessions.create_session(client=orig_client, label=orig_label)
        audit("revoke_sessions", actor="user", tier="A", reason=f"退出所有设备，吊销 {count} 个会话")
        return {"ok": True, "revoked": count, **_token_payload(new_token)}
    else:
        new_token = sessions.create_session()
        _set_session_cookie(response, new_token, request)
        audit("revoke_sessions", actor="user", tier="A", reason=f"退出所有设备，吊销 {count} 个会话")
        return {"ok": True, "revoked": count}


@app.get("/api/sessions")
async def get_sessions(request: Request):
    token, _ = _request_token(request)
    return {"items": sessions.list_sessions(token)}


@app.delete("/api/sessions/{sid}")
async def delete_session(sid: str):
    n = sessions.revoke_session_id(sid)
    if n == 0:
        raise HTTPException(status_code=404, detail="会话不存在")
    audit("revoke_session", actor="user", tier="A", reason=f"吊销设备会话 {sid}")
    return {"ok": True, "revoked": n}


@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "ts": time.time(),
        "api_version": API_VERSION,
        "initial_password_pending": os.path.isfile(_initial_password_path()),
    }


@app.get("/api/meta")
async def meta():
    """App 启动时读一次：版本、能力开关、时区和各类枚举。"""
    return {
        "ok": True,
        "api_version": API_VERSION,
        "server_time": time.time(),
        "tz": sync.TZ_NAME,
        "categories": list(rules_mod.CATEGORIES),
        "display_categories": list(DISPLAY_CATEGORIES),
        "bill_tiers": list(billing.TIERS),
        "ministries": list(governance.MINISTRIES),
        "governance_version": governance.VERSION,
        "features": {"token_auth": True, "cursor": True, "changes": True, "sessions": True},
    }


@app.get("/api/me")
async def me():
    conn = get_conn()
    n = conn.execute("SELECT COUNT(*) c FROM accounts").fetchone()["c"]
    return {"ok": True, "accounts": n, "providers": oauth_auth.public_providers(),
            "categories": rules_mod.CATEGORIES}


# ---------- 账户管理 ----------

class AccountBody(BaseModel):
    name: str = ""
    provider: str = "auto"
    email: str
    secret: str = ""          # 授权码/应用密码（OAuth 账户不用）
    imap_host: str = ""
    imap_port: int = 993
    poll_interval: int = 300
    color: str = "#38bdf8"
    enabled: bool = True


def _acc_public(row) -> dict:
    d = dict(row)
    for k in ("secret_enc", "oauth_refresh_enc", "oauth_access_enc", "oauth_client_id"):
        d.pop(k, None)
    d["has_secret"] = bool(row["secret_enc"] or row["oauth_refresh_enc"])
    st = sync.get_status().get(str(row["id"]))
    d["sync_state"] = st or {"state": "idle", "msg": "", "ts": 0, "new": 0}
    return d


def _list_accounts_sync():
    conn = get_conn()
    rows = conn.execute("SELECT * FROM accounts ORDER BY id").fetchall()
    # 一条聚合查询代替每个账户两条 COUNT；回收站里的邮件不计入
    counts = {
        r["account_id"]: (r["total"] or 0, r["unread"] or 0)
        for r in conn.execute(
            """SELECT account_id, COUNT(*) AS total, SUM(unread) AS unread
               FROM messages WHERE deleted_ts=0 GROUP BY account_id""").fetchall()
    }
    out = []
    for r in rows:
        d = _acc_public(r)
        d["total"], d["unread"] = counts.get(r["id"], (0, 0))
        out.append(d)
    return out


@app.get("/api/accounts")
async def list_accounts():
    return await asyncio.to_thread(_list_accounts_sync)


def _resolve_host(body: AccountBody) -> tuple[str, int]:
    """密码类账户的 IMAP 主机：自定义邮箱用用户填写的，其他用服务商表里的。"""
    meta = providers.get(body.provider)
    if body.provider == "custom" or meta is None:
        host, port = body.imap_host.strip(), body.imap_port or 993
    else:
        host, port = meta.host_for("password"), meta.imap_port
    if not host:
        raise HTTPException(status_code=400, detail="缺少 IMAP 服务器地址")
    if not (1 <= int(port) <= 65535):
        raise HTTPException(status_code=400, detail="IMAP 端口超出范围，请填写 1-65535 之间的端口")
    return host, int(port)


def _normalize_account_body(body: AccountBody):
    requested = (body.provider or "auto").strip().lower()
    normalized_email = body.email.strip().lower()
    detected = oauth_auth.detect_provider(normalized_email)
    if requested in ("", "auto"):
        requested = detected
    elif requested != "custom" and detected != "custom" and requested != detected:
        label = providers.get(detected).label
        raise HTTPException(
            status_code=400,
            detail=f"邮箱域名已识别为「{label}」，请使用自动识别或选择匹配的服务商",
        )
    body.provider, body.email = oauth_auth.normalize_account_identity(requested, normalized_email)
    body.poll_interval = min(86400, max(60, body.poll_interval or 300))


def _require_secret_method(provider: str):
    meta = providers.get(provider)
    if meta is not None and meta.secret is None:
        raise HTTPException(status_code=400,
                            detail=f"{meta.label} 只能通过 OAuth 登录添加，不支持授权码或密码")


def _resolve_update_host(row, body: AccountBody) -> tuple[str, int]:
    if row["auth_type"] == "oauth" and not body.secret:
        same_identity = (
            body.provider == row["provider"]
            and body.email == row["email"].strip().lower()
        )
        if not same_identity:
            raise HTTPException(
                status_code=400,
                detail="OAuth 账户的服务商和邮箱地址不能直接修改，请重新登录",
            )
        return row["imap_host"], row["imap_port"]
    host, port = _resolve_host(body)
    changed_login = (
        body.provider != row["provider"]
        or body.email != row["email"].strip().lower()
        or host != row["imap_host"]
        or port != row["imap_port"]
    )
    if changed_login and not body.secret:
        raise HTTPException(status_code=400, detail="修改邮箱登录信息时必须重新填写凭据")
    return host, port


async def _probe_password_account(body: AccountBody, host: str, port: int):
    if not body.secret:
        return
    probe = {
        "provider": body.provider,
        "auth_type": "password",
        "imap_host": host,
        "imap_port": port,
        "email": body.email,
    }
    try:
        await asyncio.to_thread(oauth_auth.probe_connection, probe, body.secret)
    except Exception as exc:
        logging.getLogger("mailhub").warning(
            "账户连接探测失败：provider=%s type=%s", body.provider, type(exc).__name__)
        detail = f"连接测试失败: {mail_client.connection_error_text(exc)[:150]}"
        meta = providers.get(body.provider)
        # 最常见的错误是填了网页登录密码：明确提示这里要的是哪种密码
        if meta and meta.secret and meta.secret.kind == providers.APP_PASSWORD \
                and mail_client.is_auth_failure(exc):
            detail += f"。请确认填写的是「{meta.secret.input_label}」，不是网页登录密码"
        raise HTTPException(status_code=400, detail=detail) from exc


@app.post("/api/accounts")
async def create_account(body: AccountBody):
    _normalize_account_body(body)
    _require_secret_method(body.provider)
    if not body.secret:
        raise HTTPException(status_code=400, detail="缺少授权码/密码")
    conn = get_conn()
    existing = conn.execute(
        "SELECT id FROM accounts WHERE provider=? AND lower(email)=?",
        (body.provider, body.email)).fetchone()
    if existing:
        raise HTTPException(status_code=409,
                            detail="这个邮箱已经添加过了，请在账户列表里编辑或重新授权")
    host, port = _resolve_host(body)
    await _probe_password_account(body, host, port)
    color = oauth_auth.normalize_color(body.color)
    secret_enc = encrypt(body.secret)
    # 探测耗时较长，写入前用 BEGIN IMMEDIATE 复核查重，消除并发双击重复建号竞态
    conn.execute("BEGIN IMMEDIATE")
    try:
        duplicate = conn.execute(
            "SELECT id FROM accounts WHERE provider=? AND lower(email)=?",
            (body.provider, body.email)).fetchone()
        if duplicate:
            conn.rollback()
            raise HTTPException(status_code=409,
                                detail="这个邮箱已经添加过了，请在账户列表里编辑或重新授权")
        cur = conn.execute(
            """INSERT INTO accounts(name, provider, email, imap_host, imap_port, auth_type,
                                    secret_enc, poll_interval, color, enabled, created_ts)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (body.name or body.email, body.provider, body.email, host, port, "password",
             secret_enc, body.poll_interval, color, int(body.enabled), time.time()),
        )
        conn.commit()
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        raise
    sync.engine.trigger(cur.lastrowid)
    await asyncio.to_thread(imap_idle.manager.reconcile)
    return {"ok": True, "id": cur.lastrowid}


@app.put("/api/accounts/{acc_id}")
async def update_account(acc_id: int, body: AccountBody):
    conn = get_conn()
    row = conn.execute("SELECT * FROM accounts WHERE id=?", (acc_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="账户不存在")
    _normalize_account_body(body)
    if body.secret:
        _require_secret_method(body.provider)
    host, port = _resolve_update_host(row, body)
    await _probe_password_account(body, host, port)
    conn.execute(
        """UPDATE accounts SET name=?, provider=?, email=?, imap_host=?, imap_port=?,
           poll_interval=?, color=?, enabled=? WHERE id=?""",
        (body.name or body.email, body.provider, body.email, host, port,
         body.poll_interval, oauth_auth.normalize_color(body.color), int(body.enabled), acc_id),
    )
    if body.secret:
        conn.execute("""UPDATE accounts SET auth_type='password', secret_enc=?,
                     oauth_refresh_enc='', oauth_access_enc='', oauth_expires=0,
                     oauth_client_id='', oauth_scope='', oauth_reauth_required=0, last_error=''
                     WHERE id=?""", (encrypt(body.secret), acc_id))
    conn.commit()
    await asyncio.to_thread(imap_idle.manager.reconcile)
    return {"ok": True}


def _delete_account_sync(acc_id: int) -> str | None:
    """删除账户并提交（级联删掉该账户的全部本地邮件）；账户不存在时返回 None。

    删邮件是重活，放到工作线程里跑；工作线程用自己线程本地的 SQLite 连接，
    所以查询、删除和提交都在这里一次做完。
    """
    conn = get_conn()
    row = conn.execute("SELECT email FROM accounts WHERE id=?", (acc_id,)).fetchone()
    if not row:
        return None
    email = row["email"]
    conn.execute("DELETE FROM accounts WHERE id=?", (acc_id,))
    conn.commit()
    return email


@app.delete("/api/accounts/{acc_id}")
async def delete_account(acc_id: int):
    email = await asyncio.to_thread(_delete_account_sync, acc_id)
    if email is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    # 同步引擎与实验性 IDLE 唤醒器挂着的状态、锁和长连接一起清掉
    sync.forget_account(acc_id)
    await asyncio.to_thread(imap_idle.manager.stop_account, acc_id)
    await asyncio.to_thread(imap_idle.manager.reconcile)
    audit("delete_account", actor="user", tier="C", target_ids=[acc_id],
          reason=f"删除账户 {email}，本地邮件一并删除")
    return {"ok": True}


@app.post("/api/accounts/{acc_id}/sync")
async def sync_now(acc_id: int):
    sync.engine.trigger(acc_id)
    return {"ok": True}


@app.post("/api/accounts/{acc_id}/test")
async def test_account(acc_id: int):
    conn = get_conn()
    row = conn.execute("SELECT * FROM accounts WHERE id=?", (acc_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="账户不存在")
    acc = dict(row)
    try:
        secret = await asyncio.to_thread(sync.resolve_secret, acc)
        await asyncio.to_thread(oauth_auth.probe_connection, acc, secret)
        return {"ok": True, "msg": "连接正常"}
    except Exception as e:
        # 原始异常只写服务器日志，而且只记类型和账户 id：异常文本里可能带凭据，也会暴露服务器平台
        logging.getLogger("mailhub").warning(
            "测试连接失败：account=%s type=%s", acc_id, type(e).__name__)
        return {"ok": False, "msg": mail_client.connection_error_text(e)}


@app.post("/api/sync-all")
async def sync_all():
    sync.engine.trigger_all()
    return {"ok": True}


@app.get("/api/status")
async def sync_status():
    return sync.get_status()


@app.get("/api/connectors")
async def list_connectors():
    """返回已注册的邮箱接入后端及其协议能力，供诊断与扩展验证。"""
    return {"items": connectors.registry.describe()}


# ---------- 邮件 ----------

def _escape_like(text: str) -> str:
    """把 LIKE 的通配符转义成普通字符，搜索 % 时不会匹配到所有邮件。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# trigram 分词器至少要 3 个字符才能做子串匹配，更短的关键词仍用 LIKE
FTS_MIN_QUERY_LEN = 3


def _fts_phrase(q: str) -> str:
    """把关键词包成 FTS5 短语：两端加双引号、内部的双引号写成两个，

    用户输入的 * % _ ( OR 之类不会被当成 FTS 查询语法。
    """
    return '"' + q.replace('"', '""') + '"'


def _fts_searchable(q: str) -> bool:
    """关键词能否交给三元组索引：够长、索引可用、且不含 FTS5 短语解析不了的 NUL。"""
    return len(q) >= FTS_MIN_QUERY_LEN and "\x00" not in q and db.fts_search_available()


def _message_filter(category: str, account: int, unread: int, q: str,
                    bill_tier: str, has_attach: int = -1, risk: str = "",
                    attention: int = 0) -> tuple[str, list]:
    """收件箱筛选条件；列表和「选择全部」共用，保证两者选中的是同一批邮件。"""
    where, args = ["1=1"], []
    if category:
        where.append("m.category=?"); args.append(category)
    if bill_tier in billing.TIERS:
        where.append("m.bill_tier=?"); args.append(bill_tier)
    if account:
        where.append("m.account_id=?"); args.append(account)
    if unread in (0, 1):
        where.append("m.unread=?"); args.append(unread)
    if has_attach in (0, 1):
        where.append("m.has_attach=?"); args.append(has_attach)
    if attention == 1:
        where.append("(m.category IN ('重要','安全','可疑') OR m.importance >= 4)")
    risk_val = (risk or "").strip().lower()
    if risk_val == "any":
        where.append("m.risk_level IN ('low','medium','high')")
    elif risk_val in ("none", "low", "medium", "high"):
        where.append("m.risk_level=?"); args.append(risk_val)
    if q:
        if _fts_searchable(q):
            # 三元组索引做子串匹配，等价于下面 4 个字段的 LIKE，但用得上索引；
            # trigram 对 ASCII 字母不区分大小写，和 LIKE 的行为一致
            where.append("m.id IN (SELECT rowid FROM messages_fts"
                         " WHERE messages_fts MATCH ?)")
            args.append(_fts_phrase(q))
        else:
            where.append("(m.subject LIKE ? ESCAPE '\\' OR m.sender_addr LIKE ? ESCAPE '\\'"
                         " OR m.sender_name LIKE ? ESCAPE '\\' OR m.snippet LIKE ? ESCAPE '\\')")
            like = f"%{_escape_like(q)}%"
            args += [like, like, like, like]
    where.append("m.deleted_ts=0")   # 回收站内容不出现在收件箱
    return " AND ".join(where), args


# 「选择全部」一次最多取这么多封；批量接口每次处理 500 封，前端分批提交
SELECT_ALL_LIMIT = 5000


@app.get("/api/messages/ids")
async def list_message_ids(category: str = "", account: int = 0, unread: int = -1,
                           q: str = "", bill_tier: str = "", has_attach: int = -1,
                           risk: str = "", attention: int = 0):
    """当前筛选条件下全部邮件的 id（跨页全选用）。"""
    cond, args = _message_filter(
        category, account, unread, q, bill_tier, has_attach, risk, attention)
    conn = get_conn()
    total = conn.execute(f"SELECT COUNT(*) c FROM messages m WHERE {cond}", args).fetchone()["c"]
    rows = conn.execute(
        f"SELECT m.id FROM messages m WHERE {cond} ORDER BY m.date_ts DESC, m.id DESC LIMIT ?",
        args + [SELECT_ALL_LIMIT]).fetchall()
    return {"total": total, "ids": [r["id"] for r in rows], "limit": SELECT_ALL_LIMIT}


def _encode_cursor(date_ts: float, msg_id: int) -> str:
    """把 (date_ts, id) 编成不透明游标，客户端原样回传即可。

    用 repr 写 float，能精确往返；客户端把游标当十进制字符串转一手会丢精度，
    所以这里不让它们碰数字。
    """
    import base64

    raw = f"{date_ts!r}|{msg_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(token: str) -> tuple[float, int]:
    import base64

    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
        ts_text, _, id_text = raw.partition("|")
        date_ts, msg_id = float(ts_text), int(id_text)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="无效的分页游标") from None
    # id 必须为正；NaN 会让比较全部失效，一并拒绝
    if msg_id <= 0 or date_ts != date_ts:
        raise HTTPException(status_code=400, detail="无效的分页游标")
    return date_ts, msg_id


def _list_messages_sync(category: str = "", account: int = 0, unread: int = -1,
                        q: str = "", page: int = 1, page_size: int = 40, bill_tier: str = "",
                        before_ts: float = 0, before_id: int = 0, cursor: str = "",
                        has_attach: int = -1, risk: str = "", attention: int = 0):
    conn = get_conn()
    if cursor:
        # 不透明游标优先于旧的 before_ts / before_id
        before_ts, before_id = _decode_cursor(cursor)
    cond, args = _message_filter(
        category, account, unread, q, bill_tier, has_attach, risk, attention)
    page_size = min(100, max(10, page_size))
    # 游标分页：按 (date_ts, id) 取下一页，不用 OFFSET，也不统计总数
    cursor_mode = before_id > 0
    if cursor_mode:
        cond += " AND (m.date_ts < ? OR (m.date_ts = ? AND m.id < ?))"
        args = args + [before_ts, before_ts, before_id]
        total = None
        tail = "LIMIT ?"
        tail_args = [page_size]
    else:
        total = conn.execute(f"SELECT COUNT(*) c FROM messages m WHERE {cond}", args).fetchone()["c"]
        tail = "LIMIT ? OFFSET ?"
        tail_args = [page_size, (max(1, page) - 1) * page_size]
    rows = conn.execute(
        f"""SELECT m.id, m.account_id, m.uid, m.subject, m.sender_name, m.sender_addr,
                   m.date_ts, m.snippet, m.category, m.otp_code, m.importance, m.summary,
                   m.unread, m.has_attach, m.bill_tier, m.risk_level,
                   a.name AS account_name, a.color AS account_color
            FROM messages m JOIN accounts a ON a.id=m.account_id
            WHERE {cond} ORDER BY m.date_ts DESC, m.id DESC {tail}""",
        args + tail_args,
    ).fetchall()
    # 与 /api/changes 一致地补上展示分类；网页端会忽略多出来的字段
    items = []
    for r in rows:
        d = dict(r)
        d["display_category"] = _display_category(d["category"], d["bill_tier"])
        items.append(d)
    next_cursor = None
    if len(items) == page_size:
        last = items[-1]
        next_cursor = {"before_ts": last["date_ts"], "before_id": last["id"],
                       "token": _encode_cursor(last["date_ts"], last["id"])}
    return {"total": total, "page": page, "items": items, "next_cursor": next_cursor}


@app.get("/api/messages")
async def list_messages(category: str = "", account: int = 0, unread: int = -1,
                        q: str = "", page: int = 1, page_size: int = 40, bill_tier: str = "",
                        before_ts: float = 0, before_id: int = 0, cursor: str = "",
                        has_attach: int = -1, risk: str = "", attention: int = 0):
    return await asyncio.to_thread(_list_messages_sync, category, account, unread, q, page,
                                   page_size, bill_tier, before_ts, before_id, cursor,
                                   has_attach, risk, attention)


# ---------- 已读状态双向同步：本地改动登记 ----------

def _register_flag_push(conn, ids: list[int], flag: int) -> list[int]:
    """登记「待写回服务器的已读状态」；实现见 message_ops.register_flag_push。"""
    return message_ops.register_flag_push(conn, ids, flag)


def _trigger_read_state_sync(account_ids: list[int]):
    """让这些账户尽快跑一次同步；同一请求里每个账户只触发一次。"""
    for acc_id in sorted(set(account_ids)):
        sync.engine.trigger(acc_id)


@app.get("/api/messages/{msg_id}")
async def get_message(msg_id: int, mark_read: bool = True):
    conn = get_conn()
    row = conn.execute(
        """SELECT m.*, a.name AS account_name, a.color AS account_color
           FROM messages m JOIN accounts a ON a.id=m.account_id
           WHERE m.id=? AND m.deleted_ts=0""",
        (msg_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="邮件不存在")
    d = dict(row)
    # 打开即本地标记已读（服务器端标记由前端显式调用）；
    # App 预览用 mark_read=false 只看内容，不改未读状态
    if mark_read and d["unread"]:
        push = sync.read_state_sync_enabled()
        if push:
            # 开关开启：本地标已读的同时登记待推送，下一次同步写回服务器 \Seen
            accounts = _register_flag_push(conn, [int(d["id"])], 1)
        else:
            conn.execute("UPDATE messages SET unread=0 WHERE id=?", (msg_id,))
        conn.commit()
        if push:
            _trigger_read_state_sync(accounts)
    return d


# ---------- 增量变更（App 后台通知） ----------

CHANGES_MAX_LIMIT = 200


def _changes_sync(after_id: int = 0, limit: int = 50):
    conn = get_conn()
    limit = min(CHANGES_MAX_LIMIT, max(1, limit))
    now = time.time()
    max_id = int(conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS m FROM messages").fetchone()["m"])
    if after_id <= 0:
        # 初始化调用：只告诉客户端当前水位，不补发历史邮件
        return {"items": [], "cursor": max_id, "reset": False}
    if after_id > max_id:
        # 数据库被恢复成旧备份时 max_id 会倒退，客户端游标比它大就永远卡住；
        # 让客户端从头重新拉一遍（reset 信号）
        return {"items": [], "cursor": max_id, "reset": True}
    # 屏障：还没治理完的新邮件先挡住它和它之后的邮件，避免客户端看到待定级的旧标签。
    # 超过 1 小时仍未治理的邮件不再挡路，治理任务挂掉也不会让通知永久卡住。
    pending_sql, pending_args = governance.pending_clause(now)
    barrier_row = conn.execute(
        f"""SELECT MIN(m.id) AS b FROM messages m
            WHERE m.id > ? AND m.deleted_ts=0 AND m.created_ts >= ?
              AND {pending_sql}""",
        [after_id, now - 3600, *pending_args],
    ).fetchone()
    barrier = barrier_row["b"] if barrier_row and barrier_row["b"] is not None else 0
    cond, args = "m.id > ? AND m.deleted_ts=0", [after_id]
    if barrier:
        cond += " AND m.id < ?"
        args.append(barrier)
    rows = conn.execute(
        f"""SELECT m.id, m.account_id, a.name AS account_name, m.subject, m.sender_name,
                   m.sender_addr, m.date_ts, m.category, m.bill_tier, m.importance,
                   m.otp_code, m.risk_level, m.unread
            FROM messages m LEFT JOIN accounts a ON a.id=m.account_id
            WHERE {cond} ORDER BY m.id LIMIT ?""",
        args + [limit],
    ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d["display_category"] = _display_category(d["category"], d["bill_tier"])
        items.append(d)
    if items:
        cursor = int(items[-1]["id"])
    elif barrier:
        cursor = barrier - 1
    else:
        cursor = max_id
    return {"items": items, "cursor": max(cursor, after_id), "reset": False}


@app.get("/api/changes")
async def list_changes(after_id: int = 0, limit: int = 50):
    return await asyncio.to_thread(_changes_sync, after_id, limit)


def _retier_bills_sync(template: str = "") -> int:
    """在工作线程里重新定级（不调用 AI）。

    重新定级会扫全部账单并逐条回写，属于重活；工作线程只能用自己线程本地的
    SQLite 连接，所以调用前同一流程里的写入必须已经 commit。
    """
    conn = get_conn()
    if template:
        return governance.retier_bills(conn, template=template)
    return governance.retier_bills(conn)


class BillTierBody(BaseModel):
    tier: str
    similar: bool = True        # 同类邮件（同发件域名 + 同标题模板）以后都按这个等级


@app.post("/api/messages/{msg_id}/bill-tier")
async def set_bill_tier(msg_id: int, body: BillTierBody):
    """用户把一封账单改为重要/一般；勾选 similar 时记住偏好并立即应用到同类账单。"""
    if body.tier not in billing.TIERS:
        raise HTTPException(status_code=400, detail="等级只能是「重要」或「一般」")
    conn = get_conn()
    row = conn.execute(
        "SELECT id, category, importance, template_key, bill_facets FROM messages "
        "WHERE id=? AND deleted_ts=0", (msg_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="邮件不存在")
    if row["category"] != "账单":
        raise HTTPException(status_code=400, detail="只有账单可以设置重要/一般")
    try:
        facets = json.loads(row["bill_facets"] or "{}")
    except (TypeError, ValueError):
        facets = {}
    importance = billing.tier_importance(body.tier, facets, int(row["importance"] or 0))
    conn.execute("UPDATE messages SET bill_tier=?, bill_tier_locked=1, importance=? WHERE id=?",
                 (body.tier, importance, msg_id))
    similar = 0
    key = row["template_key"] or ""
    if body.similar and key:
        conn.execute(
            "INSERT INTO bill_prefs(template_key, tier, created_ts) VALUES(?,?,?) "
            "ON CONFLICT(template_key) DO UPDATE SET tier=excluded.tier, created_ts=excluded.created_ts",
            (key, body.tier, time.time()))
        conn.commit()
        similar = await asyncio.to_thread(_retier_bills_sync, key)
    conn.commit()
    audit("bill_tier", actor="user", tier="A", target_ids=[msg_id],
          reason=f"设为{body.tier}账单" + ("，同类邮件以后都按此等级" if body.similar else ""))
    return {"ok": True, "tier": body.tier, "similar_updated": similar}


class UnsubscribeBody(BaseModel):
    confirmed: bool = False        # C 类对外不可逆动作，需前端显式二次确认


@app.post("/api/messages/{msg_id}/unsubscribe")
async def unsubscribe_message(msg_id: int, body: UnsubscribeBody):
    """按 RFC 8058 向发件方提交安全一键退订 POST 请求（单封确认、固定公网 IP 直连）。"""
    conn = get_conn()
    row = conn.execute(
        """SELECT id, category, importance, has_attach, risk_level,
                  unsubscribe, unsubscribe_kind, unsubscribe_target, unsubscribed_ts
           FROM messages WHERE id=? AND deleted_ts=0""",
        (msg_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="邮件不存在")

    target_url = row["unsubscribe_target"] or ""
    host = unsubscribe.extract_ascii_host(target_url)
    done_ts = float(row["unsubscribed_ts"] or 0)
    if unsubscribe.throttle.is_in_progress(msg_id):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "in_progress",
                "message": "该邮件正在执行退订请求，请勿重复提交",
            },
        )
    if done_ts > 0:
        return {
            "ok": True,
            "id": msg_id,
            "already_unsubscribed": True,
            "unsubscribed_ts": done_ts,
            "host": host,
        }

    if (row["unsubscribe_kind"] or "") != "one_click":
        raise HTTPException(status_code=400, detail="该邮件不支持一键退订")

    if (row["risk_level"] or "") in ("medium", "high") or row["category"] == "可疑":
        reason = "安全策略拦截：中高风险或可疑邮件禁止自动退订"
        audit("unsubscribe", actor="user", tier="C", target_ids=[msg_id],
              allowed=False, reversible=False, reason=reason)
        raise HTTPException(status_code=403, detail=reason)

    if not host:
        raise HTTPException(status_code=400, detail="退订地址无效")

    allowed, tier, _ = policy.evaluate(
        "unsubscribe", dict(row), actor="user", confirmed=body.confirmed,
    )
    if not allowed:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "confirm_required",
                "message": "一键退订属于对外不可逆动作，请先确认",
            },
        )

    verdict = unsubscribe.throttle.begin(msg_id)
    if not verdict.allowed:
        if verdict.in_progress:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "in_progress",
                    "message": verdict.reason,
                },
            )
        raise HTTPException(
            status_code=429,
            detail=verdict.reason,
            headers={"Retry-After": str(verdict.retry_after)},
        )

    record_cooldown = False
    transport_succeeded = False
    try:
        result = await asyncio.to_thread(unsubscribe.execute_one_click, target_url)
        transport_succeeded = True
    except unsubscribe.UnsubscribeInvalidUrlError:
        raise HTTPException(status_code=400, detail="退订地址无效") from None
    except unsubscribe.UnsubscribeBlockedError:
        reason = f"安全策略拦截：退订域名 {host} 解析到非公网地址"
        audit("unsubscribe", actor="user", tier=tier, target_ids=[msg_id],
              allowed=False, reversible=False, reason=reason)
        raise HTTPException(status_code=403, detail=reason) from None
    except unsubscribe.UnsubscribeTimeoutError:
        record_cooldown = True
        reason = f"向 {host} 发送一键退订超时"
        audit("unsubscribe", actor="user", tier=tier, target_ids=[msg_id],
              allowed=True, reversible=False, reason=reason)
        raise HTTPException(status_code=504, detail=reason) from None
    except unsubscribe.UnsubscribeUpstreamError as exc:
        record_cooldown = True
        reason = f"向 {host} 发送一键退订失败：{exc.reason}"
        audit("unsubscribe", actor="user", tier=tier, target_ids=[msg_id],
              allowed=True, reversible=False, reason=reason)
        raise HTTPException(status_code=502, detail=reason) from None
    finally:
        if not transport_succeeded:
            unsubscribe.throttle.finish(msg_id, record_cooldown=record_cooldown)

    now_ts = time.time()
    try:
        conn = get_conn()
        conn.execute("UPDATE messages SET unsubscribed_ts=? WHERE id=?", (now_ts, msg_id))
        conn.commit()
        audit(
            "unsubscribe",
            actor="user",
            tier=tier,
            target_ids=[msg_id],
            allowed=True,
            reversible=False,
            reason=f"已向 {result.host} 发送 RFC 8058 一键退订请求（HTTP {result.status_code}）",
        )
    finally:
        # 保持 in-flight 到幂等标记与审计落库，避免网络完成和写库之间再次发出 POST。
        unsubscribe.throttle.finish(msg_id, record_cooldown=False)
    return {
        "ok": True,
        "id": msg_id,
        "already_unsubscribed": False,
        "unsubscribed_ts": now_ts,
        "host": result.host,
    }


class CategoryUpdateBody(BaseModel):
    category: str
    clear_risk: bool = False       # 用户确认误报风险时可选清除风险标记
    create_rule: str = ""          # "" | "sender" | "domain"：顺手建立发件人/域名规则


def _ministry_for_category(category: str) -> str:
    if category == "可疑":
        return "刑部"
    return governance._CATEGORY_MINISTRY.get(category, "吏部")


@app.post("/api/messages/{msg_id}/category")
async def update_message_category(msg_id: int, body: CategoryUpdateBody):
    """人工修正单封邮件分类：全程可审计、可撤销，并支持一键生成发件人规则。"""
    if body.category not in rules_mod.CATEGORIES:
        raise HTTPException(status_code=400, detail="非法分类")
    if body.create_rule not in ("", "sender", "domain"):
        raise HTTPException(status_code=400, detail="create_rule 必须是 sender 或 domain")
    conn = get_conn()
    row = conn.execute(
        """SELECT id, subject, sender_addr, body_text, category, importance, confidence,
                  needs_review, governance_source, governance_reason, governance_version,
                  governance_ministry, governance_action, governance_ts,
                  risk_level, risk_reasons, template_key, bill_tier, bill_facets, bill_tier_locked
           FROM messages WHERE id=? AND deleted_ts=0""",
        (msg_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="邮件不存在")
    prev = dict(row)
    now_ts = time.time()
    new_cat = body.category
    prev_risk_level = prev["risk_level"] or ""
    if (prev_risk_level in ("medium", "high") or prev["category"] == "可疑") \
            and new_cat != "可疑" and not body.clear_risk:
        raise HTTPException(
            status_code=400,
            detail="中高风险或「可疑」邮件修改分类前，请先勾选「清除风险标记」",
        )
    new_imp = governance._default_importance(new_cat)
    new_risk = "none" if (body.clear_risk and new_cat != "可疑") else (prev_risk_level or "none")
    new_risk_reasons = "" if (body.clear_risk and new_cat != "可疑") else (prev["risk_reasons"] or "")
    new_bill_tier = prev["bill_tier"] or ""
    new_bill_facets = prev["bill_facets"] or "{}"
    new_bill_locked = int(prev["bill_tier_locked"] or 0)
    template_key = prev["template_key"] or billing.template_key(
        prev["sender_addr"] or "", prev["subject"] or "")
    if new_cat == "账单":
        bill_source = prev
        if prev["category"] != "账单":
            # 从其它分类改到账单时，旧的锁定等级/画像不属于账单，先清掉再定级
            bill_source = {**prev, "bill_tier": "", "bill_tier_locked": 0}
            new_bill_locked = 0
        bill = governance.decide_bill(conn, {**bill_source, "template_key": template_key},
                                      cfg=governance.bill_config(), now=now_ts)
        new_bill_tier = bill["tier"]
        new_bill_facets = json.dumps(bill["facets"], ensure_ascii=False, sort_keys=True)
        new_imp = billing.tier_importance(new_bill_tier, bill["facets"], new_imp)
    else:
        new_bill_tier = ""
        new_bill_facets = "{}"
        new_bill_locked = 0

    reason = f"用户手动修正分类：「{prev['category']}」→「{new_cat}」"
    if body.clear_risk and new_cat != "可疑" and (
        prev_risk_level not in ("", "none") or prev["category"] == "可疑"
    ):
        reason += "（已确认非风险邮件）"
    conn.execute(
        """UPDATE messages
           SET category=?, importance=?, confidence=1.0, needs_review=0,
               governance_version=?, governance_ministry=?, governance_action='label_only',
               governance_source='user', governance_reason=?, governance_ts=?,
               risk_level=?, risk_reasons=?, template_key=?,
               bill_tier=?, bill_facets=?, bill_tier_locked=?
           WHERE id=?""",
        (
            new_cat, new_imp, governance.VERSION, _ministry_for_category(new_cat),
            reason, now_ts, new_risk, new_risk_reasons, template_key,
            new_bill_tier, new_bill_facets, new_bill_locked, msg_id,
        ),
    )

    rule_id = 0
    created_rule_snapshot: dict | None = None
    sender_addr = (prev["sender_addr"] or "").strip().lower()
    if body.create_rule and sender_addr:
        if body.create_rule == "sender":
            pattern = f"^{re.escape(sender_addr)}$"
            rname = f"发件人 {sender_addr}"
        else:
            domain = sender_addr.rsplit("@", 1)[-1] if "@" in sender_addr else ""
            pattern = f"@{re.escape(domain)}$" if domain else ""
            rname = f"域名 {domain}" if domain else ""
        if pattern:
            existing_rule = conn.execute(
                "SELECT id FROM rules WHERE field='sender' AND pattern=? AND category=? AND enabled=1",
                (pattern, new_cat),
            ).fetchone()
            if existing_rule:
                rule_id = int(existing_rule["id"])
            else:
                rule_name = rname[:80]
                cur = conn.execute(
                    "INSERT INTO rules(name, field, pattern, category, priority, enabled) VALUES(?,?,?,?,?,1)",
                    (rule_name, "sender", pattern, new_cat, 50),
                )
                rule_id = int(cur.lastrowid)
                created_rule_snapshot = {
                    "id": rule_id,
                    "name": rule_name,
                    "field": "sender",
                    "pattern": pattern,
                    "category": new_cat,
                    "priority": 50,
                    "enabled": 1,
                }
                reason += f"；已创建规则 #{rule_id}"
    conn.commit()
    undo_payload = {
        "id": msg_id,
        "category": prev["category"],
        "importance": int(prev["importance"] or 0),
        "confidence": float(prev["confidence"] or 0),
        "needs_review": int(prev["needs_review"] or 0),
        "governance_source": prev["governance_source"] or "",
        "governance_reason": prev["governance_reason"] or "",
        "governance_version": prev["governance_version"] or "",
        "governance_ministry": prev["governance_ministry"] or "",
        "governance_action": prev["governance_action"] or "",
        "governance_ts": float(prev["governance_ts"] or 0),
        "risk_level": prev["risk_level"] or "none",
        "risk_reasons": prev["risk_reasons"] or "",
        "template_key": prev["template_key"] or "",
        "bill_tier": prev["bill_tier"] or "",
        "bill_facets": prev["bill_facets"] or "{}",
        "bill_tier_locked": int(prev["bill_tier_locked"] or 0),
    }
    if created_rule_snapshot is not None:
        undo_payload["created_rule"] = created_rule_snapshot
    audit_id = audit("change_category", actor="user", tier="A", target_ids=[msg_id],
                     reason=reason, reversible=True, undo_payload=undo_payload)
    return {
        "ok": True,
        "id": msg_id,
        "category": new_cat,
        "bill_tier": new_bill_tier,
        "display_category": _display_category(new_cat, new_bill_tier),
        "risk_level": new_risk,
        "audit_id": audit_id,
        "rule_id": rule_id,
    }


@app.get("/api/messages/{msg_id}/decisions")
async def message_decisions(msg_id: int, limit: int = 20):
    """返回单封邮件的三省六部裁决溯源（含六部布尔/枚举证据，不含正文）。"""
    conn = get_conn()
    row = conn.execute(
        """SELECT id, category, bill_tier, confidence, importance, risk_level, risk_reasons,
                  governance_version, governance_ministry, governance_action,
                  governance_source, governance_reason, governance_ts
           FROM messages WHERE id=?""",
        (msg_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="邮件不存在")
    cap = max(1, min(50, int(limit or 20)))
    hist_rows = conn.execute(
        """SELECT id, run_id, ts, version, ministry, category_before, category_after,
                  confidence, source, fallback, reason, evidence
           FROM governance_decisions WHERE message_id=? ORDER BY ts DESC, id DESC LIMIT ?""",
        (msg_id, cap),
    ).fetchall()
    decisions = []
    for r in hist_rows:
        item = dict(r)
        try:
            ev = json.loads(item.get("evidence") or "{}")
        except (TypeError, json.JSONDecodeError):
            ev = {}
        item["evidence"] = ev if isinstance(ev, dict) else {}
        decisions.append(item)
    cur = dict(row)
    cur["display_category"] = _display_category(cur["category"], cur["bill_tier"])
    return {"message_id": msg_id, "current": cur, "decisions": decisions}


BATCH_CATEGORY_SKIP_REASON = "中高风险或「可疑」邮件需逐封确认并勾选「清除风险标记」，批量改分类已自动跳过"


class BatchCategoryBody(BaseModel):
    ids: list[int]
    category: str


@app.post("/api/messages/batch-category")
async def batch_category(body: BatchCategoryBody):
    """批量人工修正分类，写入审计日志（纯本地标签动作，跳过中高风险与可疑邮件）。"""
    if body.category not in rules_mod.CATEGORIES:
        raise HTTPException(status_code=400, detail="非法分类")
    raw_ids = body.ids or []
    if len(raw_ids) > message_ops.SQL_CHUNK:
        raise HTTPException(
            status_code=400,
            detail=f"单次批量改分类最多 {message_ops.SQL_CHUNK} 封，请分批提交",
        )
    ids = [int(i) for i in raw_ids]
    if not ids:
        return {"ok": True, "count": 0, "skipped": 0, "skipped_reason": "", "category": body.category}
    conn = get_conn()
    now_ts = time.time()
    ministry = _ministry_for_category(body.category)
    imp = governance._default_importance(body.category)
    reason = f"用户批量修正分类为「{body.category}」"
    updated_ids: list[int] = []
    skipped_ids: list[int] = []
    prev_items: list[dict] = []
    for chunk in message_ops.chunk_ids(ids):
        ph = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"""SELECT id, category, importance, confidence, needs_review,
                       governance_source, governance_reason, governance_version,
                       governance_ministry, governance_action, governance_ts,
                       risk_level, risk_reasons, template_key,
                       bill_tier, bill_facets, bill_tier_locked
                FROM messages WHERE deleted_ts=0 AND id IN ({ph})""",
            chunk,
        ).fetchall()
        eligible_rows = []
        for r in rows:
            if body.category != "可疑" and (
                (r["risk_level"] or "") in ("medium", "high") or r["category"] == "可疑"
            ):
                skipped_ids.append(int(r["id"]))
            else:
                eligible_rows.append(r)
        found = [int(r["id"]) for r in eligible_rows]
        if not found:
            continue
        for r in eligible_rows:
            prev_items.append({
                "id": int(r["id"]),
                "category": r["category"],
                "importance": int(r["importance"] or 0),
                "confidence": float(r["confidence"] or 0),
                "needs_review": int(r["needs_review"] or 0),
                "governance_source": r["governance_source"] or "",
                "governance_reason": r["governance_reason"] or "",
                "governance_version": r["governance_version"] or "",
                "governance_ministry": r["governance_ministry"] or "",
                "governance_action": r["governance_action"] or "",
                "governance_ts": float(r["governance_ts"] or 0),
                "risk_level": r["risk_level"] or "none",
                "risk_reasons": r["risk_reasons"] or "",
                "template_key": r["template_key"] or "",
                "bill_tier": r["bill_tier"] or "",
                "bill_facets": r["bill_facets"] or "{}",
                "bill_tier_locked": int(r["bill_tier_locked"] or 0),
            })
        fph = ",".join("?" * len(found))
        conn.execute(
            f"""UPDATE messages
                SET category=?, importance=?, confidence=1.0, needs_review=0,
                    governance_version=?, governance_ministry=?, governance_action='label_only',
                    governance_source='user', governance_reason=?, governance_ts=?,
                    bill_tier=CASE WHEN ?='账单'
                        THEN (CASE WHEN category='账单' THEN bill_tier ELSE '' END)
                        ELSE '' END,
                    bill_tier_locked=CASE WHEN ?='账单'
                        THEN (CASE WHEN category='账单' THEN bill_tier_locked ELSE 0 END)
                        ELSE 0 END,
                    bill_facets=CASE WHEN ?='账单'
                        THEN (CASE WHEN category='账单' THEN bill_facets ELSE '{{}}' END)
                        ELSE '{{}}' END
                WHERE id IN ({fph})""",
            [body.category, imp, governance.VERSION, ministry, reason, now_ts,
             body.category, body.category, body.category] + found,
        )
        updated_ids.extend(found)
    if body.category == "账单" and updated_ids:
        governance.retier_bills(conn, only_missing=True)
    conn.commit()
    skipped = len(skipped_ids)
    skipped_reason = BATCH_CATEGORY_SKIP_REASON if skipped else ""
    audit_reason = reason + (f"（跳过 {skipped} 封中高风险或可疑邮件）" if skipped else "")
    audit_targets = updated_ids if updated_ids else skipped_ids
    undo_payload = {"items": prev_items} if prev_items else None
    audit_id = audit(
        "batch_category", actor="user", tier="A", target_ids=audit_targets,
        reason=audit_reason, allowed=bool(updated_ids),
        reversible=undo_payload is not None, undo_payload=undo_payload,
    )
    return {
        "ok": True,
        "count": len(updated_ids),
        "skipped": skipped,
        "skipped_reason": skipped_reason,
        "category": body.category,
        "audit_id": audit_id,
        "reversible": undo_payload is not None,
    }


class BatchBody(BaseModel):
    ids: list[int]
    action: str                 # read / unread / delete
    server: bool = False        # 是否同步操作 IMAP 服务器（= 不可逆的 purge）
    confirmed: bool = False     # 前端已弹窗确认（C 类动作必需）
    # 用户对一封受保护邮件做了单独的二次确认；只在单封操作时生效
    override_protection: bool = False


def _server_op(ids: list[int], action: str) -> tuple[list[int], list[str]]:
    """把批量操作回放到 IMAP，返回服务器确认成功的本地 ID 和错误。

    通过 asyncio.to_thread 在工作线程执行，并在该线程内取自己的 SQLite 连接。
    """
    return sync.apply_server_action(ids, action)


def _load_for_policy(conn, ids: list[int]) -> list[dict]:
    """只取策略引擎要看的列；回收站里的邮件不算。"""
    return message_ops.load_for_policy(conn, ids)


@app.post("/api/messages/batch")
async def batch_messages(body: BatchBody):
    """批量操作。删除走软删除（可撤销）；勾选 server 则升级为不可逆 purge，需显式确认。"""
    if not body.ids:
        return {"ok": True, "count": 0}
    ids = body.ids[:500]
    conn = get_conn()

    # 把外部动作名映射到策略引擎的动作名
    action = {"delete": "purge" if body.server else "soft_delete",
              "read": "read", "unread": "unread"}.get(body.action)
    if not action:
        raise HTTPException(status_code=400, detail=f"不支持的动作 {body.action}")

    # 受保护邮件只能逐封处理：批量请求即使带了 override 也不生效
    override = body.override_protection and len(set(ids)) == 1

    msgs = _load_for_policy(conn, ids)
    # 逐封过安全策略；被拦截的进响应，放行的继续往下执行
    allowed_rows, blocked = message_ops.gate(
        action, msgs, actor="user", confirmed=body.confirmed,
        override_protection=override)
    allowed_ids = [m["id"] for m in allowed_rows]

    if not allowed_ids:
        first = blocked[0]["reason"] if blocked else "无可执行目标"
        audit(action, actor="user", target_ids=ids, allowed=False, reason=first)
        headers = {"X-MailHub-Protected": "1"} if blocked and blocked[0]["protected"] else None
        raise HTTPException(status_code=403, detail=f"操作被安全策略拦截：{first}",
                            headers=headers)

    errors = []
    undo_payload = None
    push_accounts: list[int] = []
    read_state_on = sync.read_state_sync_enabled()
    if action == "purge":
        # 不可逆：先在服务器删，再按服务器确认成功的 id 移除本地行
        succeeded, errors = await asyncio.to_thread(_server_op, allowed_ids, "delete")
        allowed_ids, undo_payload = message_ops.finish_removal(
            conn, "purge", allowed_ids, server_confirmed=succeeded)
    elif action == "soft_delete":
        allowed_ids, undo_payload = message_ops.finish_removal(
            conn, "soft_delete", allowed_ids)
    elif action in ("read", "unread"):
        if body.server:
            succeeded, errors = await asyncio.to_thread(_server_op, allowed_ids, body.action)
            allowed_ids = succeeded
        if allowed_ids:
            ph = ",".join("?" * len(allowed_ids))
            conn.execute(f"UPDATE messages SET unread=? WHERE id IN ({ph})",
                         [0 if action == "read" else 1] + allowed_ids)
            if read_state_on:
                if body.server:
                    # 已经直接写到了邮箱服务器，这些邮件不再有待推送的标记
                    conn.execute(f"UPDATE messages SET flag_push=0 WHERE id IN ({ph})",
                                 allowed_ids)
                else:
                    # 纯本地改动：只给状态真的变了的邮件登记待推送，避免把没变化的
                    # 邮件也写回服务器
                    want = 0 if action == "read" else 1
                    changed = [m["id"] for m in msgs
                               if m["id"] in set(allowed_ids)
                               and int(m["unread"] or 0) != want]
                    push_accounts = _register_flag_push(conn, changed, 1 if want == 0 else -1)
            # server=True 时已读状态已经写到了邮箱服务器；撤销只能改回本地字段，
            # 两边从此不一致。所以只对纯本地的已读/未读记录撤销载荷。
            if not body.server:
                prev = {m["id"]: m["unread"] for m in msgs if m["id"] in set(allowed_ids)}
                undo_payload = {"unread": prev}
    conn.commit()
    _trigger_read_state_sync(push_accounts)

    overrode = override and action in policy.DESTRUCTIVE_ACTIONS and any(
        policy.is_protected(m)[0] for m in msgs if m["id"] in set(allowed_ids))
    reason = ("用户对受保护邮件单封二次确认" if overrode else "用户批量操作")
    if errors:
        reason += f"；{len(errors)} 个账户执行失败"
    elif blocked:
        reason += f"，{len(blocked)} 封被策略拦截"
    # 全部失败时没有发生任何同步，不能写成已同步
    if action in ("read", "unread") and body.server and allowed_ids:
        reason += "；已同步到邮件服务器，撤销只能恢复本地状态，因此不提供撤销"
    audit_id = message_ops.record_action(action, actor="user", ids=allowed_ids,
                                        reason=reason, undo_payload=undo_payload)
    return {"ok": not errors, "count": len(allowed_ids), "blocked": blocked,
            "errors": errors, "audit_id": audit_id,
            "reversible": undo_payload is not None}


class CleanBody(BaseModel):
    category: str = "验证码"
    older_days: int = 0     # 0 = 全部
    server: bool = False
    confirmed: bool = False


@app.post("/api/clean")
async def clean_messages(body: CleanBody):
    """批量清理。只允许白名单分类；默认软删除，server=True 才是不可逆清除且需确认。"""
    ok, why = policy.filter_cleanable(body.category)
    if not ok:
        audit("clean", actor="user", target_ids=[], allowed=False, reason=why)
        raise HTTPException(status_code=403, detail=why)
    if body.server and not body.confirmed:
        raise HTTPException(status_code=403,
                            detail="从邮箱服务器永久删除属 C 类动作，需前端显式确认")

    conn = get_conn()
    cutoff = time.time() - body.older_days * 86400 if body.older_days > 0 else time.time() + 1
    rows = conn.execute(
        "SELECT id FROM messages WHERE category=? AND date_ts < ? AND deleted_ts=0",
        (body.category, cutoff),
    ).fetchall()
    candidate = [r["id"] for r in rows]
    if not candidate:
        return {"ok": True, "count": 0, "errors": [], "blocked": []}

    # 逐封过受保护判定（例如带附件的验证码邮件也会被挡下）
    action = "purge" if body.server else "soft_delete"
    msgs = _load_for_policy(conn, candidate)
    allowed_rows, blocked = message_ops.gate(action, msgs, actor="user",
                                            confirmed=body.confirmed)
    ids = [m["id"] for m in allowed_rows]
    # 这个入口的响应里每项拦截只有 id 和 reason，不带 protected
    blocked = [{"id": b["id"], "reason": b["reason"]} for b in blocked]

    if not ids:
        audit_id = audit(action, actor="user", target_ids=candidate, allowed=False,
                         reason="所有候选邮件均被安全策略拦截")
        return {"ok": True, "count": 0, "errors": [], "blocked": blocked,
                "audit_id": audit_id}

    errors, undo_payload = [], None
    if body.server:
        succeeded, errors = await asyncio.to_thread(_server_op, ids, "delete")
        ids, undo_payload = message_ops.finish_removal(
            conn, "purge", ids, server_confirmed=succeeded)
    else:
        ids, undo_payload = message_ops.finish_removal(conn, "soft_delete", ids)
    conn.commit()

    audit_id = message_ops.record_action(
        action, actor="user", ids=ids,
        reason=(f"批量清理分类「{body.category}」；{len(errors)} 个账户执行失败"
                if errors else f"批量清理分类「{body.category}」"),
        undo_payload=undo_payload)
    return {"ok": not errors, "count": len(ids), "errors": errors, "blocked": blocked,
            "audit_id": audit_id, "reversible": undo_payload is not None}


# ---------- 回收站与撤销 ----------

@app.get("/api/trash")
async def list_trash(limit: int = 100):
    conn = get_conn()
    # 负数 LIMIT 在 SQLite 里等于不限制条数，先夹到 1..500
    rows = conn.execute(
        """SELECT m.id, m.subject, m.sender_addr, m.date_ts, m.category, m.deleted_ts,
                  a.name AS account_name, a.color AS account_color
           FROM messages m JOIN accounts a ON a.id=m.account_id
           WHERE m.deleted_ts > 0 ORDER BY m.deleted_ts DESC LIMIT ?""",
        (max(1, min(500, limit)),)).fetchall()
    return [dict(r) for r in rows]


class IdsBody(BaseModel):
    ids: list[int]


@app.post("/api/trash/restore")
async def restore_trash(body: IdsBody):
    if not body.ids:
        return {"ok": True, "count": 0}
    ids = body.ids[:500]
    conn = get_conn()
    restored = message_ops.restore(conn, ids)
    conn.commit()
    audit("restore", actor="user", tier="A", target_ids=ids, reason="从回收站恢复")
    return {"ok": True, "count": restored}


@app.get("/api/audit")
async def list_audit(limit: int = 50, offset: int = 0, action: str = "", allowed: int = -1):
    conn = get_conn()
    where, args = ["1=1"], []
    if action:
        where.append("action=?"); args.append(action.strip())
    if allowed in (0, 1):
        where.append("allowed=?"); args.append(allowed)
    cond = " AND ".join(where)
    rows = conn.execute(
        f"""SELECT id, ts, actor, action, tier, target_count, reason,
                  allowed, reversible, undone
           FROM audit_log WHERE {cond} ORDER BY ts DESC LIMIT ? OFFSET ?""",
        args + [max(1, min(200, limit)), max(0, offset)]).fetchall()
    total = conn.execute(f"SELECT COUNT(*) c FROM audit_log WHERE {cond}", args).fetchone()["c"]
    return {"total": total, "items": [dict(r) for r in rows]}


@app.post("/api/audit/{audit_id}/undo")
async def undo_action(audit_id: int):
    """撤销一条可逆的审计记录。不可逆动作（purge/发送类）一律拒绝。"""
    conn = get_conn()
    row = conn.execute("SELECT * FROM audit_log WHERE id=?", (audit_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="审计记录不存在")
    if row["undone"]:
        raise HTTPException(status_code=400, detail="该操作已撤销过")
    if not row["reversible"] or not row["undo_payload"]:
        raise HTTPException(status_code=400,
                            detail=f"动作「{row['action']}」不可撤销（已在邮箱服务器上永久生效）")

    restored, push_accounts, meta = message_ops.undo_with_details(
        conn, row, push_read_state=sync.read_state_sync_enabled())
    conn.commit()
    _trigger_read_state_sync(push_accounts)
    undo_reason = f"撤销审计 #{audit_id}（{row['action']}），恢复 {restored} 封"
    if meta.get("rule_note"):
        undo_reason += f"；{meta['rule_note']}"
    audit("undo", actor="user", tier="A", target_ids=[audit_id], reason=undo_reason)
    return {"ok": True, "restored": restored, **meta}


@app.get("/api/audit/export")
async def export_audit(format: str = "json", limit: int = 1000, offset: int = 0,
                       action: str = "", allowed: int = -1):
    """导出脱敏审计日志（JSON / CSV）：不含目标 id、撤销载荷与凭据，邮箱地址打码。"""
    fmt = (format or "json").strip().lower()
    if fmt not in ("json", "csv"):
        raise HTTPException(status_code=400, detail="format 必须是 json 或 csv")
    cap = max(1, min(5000, int(limit or 1000)))
    skip = max(0, int(offset or 0))
    where, args = ["1=1"], []
    if action:
        where.append("action=?"); args.append(action.strip())
    if allowed in (0, 1):
        where.append("allowed=?"); args.append(allowed)
    cond = " AND ".join(where)
    conn = get_conn()
    total = conn.execute(f"SELECT COUNT(*) c FROM audit_log WHERE {cond}", args).fetchone()["c"]
    rows = conn.execute(
        f"""SELECT id, ts, actor, action, tier, target_count, reason,
                   allowed, reversible, undone
            FROM audit_log WHERE {cond} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?""",
        args + [cap, skip],
    ).fetchall()
    items = data_portability.build_audit_export(rows)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    headers = {"Cache-Control": "no-store"}
    if fmt == "csv":
        body = data_portability.audit_export_csv(items)
        filename = f"mailhub-audit-{stamp}.csv"
        media_type = "text/csv; charset=utf-8"
    else:
        body = json.dumps({
            "format": "json",
            "exported_at": time.time(),
            "total": total,
            "returned": len(items),
            "truncated": skip + len(items) < total,
            "items": items,
        }, ensure_ascii=False, indent=2).encode("utf-8")
        filename = f"mailhub-audit-{stamp}.json"
        media_type = "application/json; charset=utf-8"
    headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    audit("export_audit", actor="user", tier="A",
          reason=f"导出脱敏审计日志（{fmt.upper()}，{len(items)} 条）")
    return Response(content=body, media_type=media_type, headers=headers)


class AuditExportBody(BaseModel):
    format: str = "json"
    limit: int = 1000
    offset: int = 0
    action: str = ""
    allowed: int = -1
    # 口令仅通过请求体传递，绝不写入 URL、日志或审计表
    passphrase: str = ""


@app.post("/api/audit/export")
async def export_audit_post(body: AuditExportBody | None = None):
    """支持口令加密的审计日志导出（口令仅走请求体，不进 URL 或审计记录）。"""
    req = body or AuditExportBody()
    fmt = (req.format or "json").strip().lower()
    if fmt not in ("json", "csv"):
        raise HTTPException(status_code=400, detail="导出格式必须是 json 或 csv")
    raw_pass = req.passphrase or ""
    if raw_pass:
        try:
            data_portability.validate_passphrase(raw_pass)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    cap = max(1, min(5000, int(req.limit or 1000)))
    skip = max(0, int(req.offset or 0))
    where, args = ["1=1"], []
    if req.action:
        where.append("action=?")
        args.append(req.action.strip())
    if req.allowed in (0, 1):
        where.append("allowed=?")
        args.append(req.allowed)
    cond = " AND ".join(where)
    conn = get_conn()
    total = conn.execute(f"SELECT COUNT(*) c FROM audit_log WHERE {cond}", args).fetchone()["c"]
    rows = conn.execute(
        f"""SELECT id, ts, actor, action, tier, target_count, reason,
                   allowed, reversible, undone
            FROM audit_log WHERE {cond} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?""",
        args + [cap, skip],
    ).fetchall()
    items = data_portability.build_audit_export(rows)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if fmt == "csv":
        plain_bytes = data_portability.audit_export_csv(items)
        base_name = f"mailhub-audit-{stamp}.csv"
        media_type = "text/csv; charset=utf-8"
    else:
        plain_bytes = json.dumps({
            "format": "json",
            "exported_at": time.time(),
            "total": total,
            "returned": len(items),
            "truncated": skip + len(items) < total,
            "items": items,
        }, ensure_ascii=False, indent=2).encode("utf-8")
        base_name = f"mailhub-audit-{stamp}.json"
        media_type = "application/json; charset=utf-8"
    if raw_pass:
        out_bytes = await asyncio.to_thread(
            data_portability.encrypt_container,
            plain_bytes,
            raw_pass,
            fmt=fmt,
            filename=base_name,
        )
        out_name = base_name + ".enc"
        media_type = "application/octet-stream"
        enc_tag = "，已口令加密"
    else:
        out_bytes = plain_bytes
        out_name = base_name
        enc_tag = ""
    headers = {
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="{out_name}"',
    }
    audit("export_audit", actor="user", tier="A",
          reason=f"导出脱敏审计日志（{fmt.upper()}，{len(items)} 条{enc_tag}）")
    return Response(content=out_bytes, media_type=media_type, headers=headers)


class BackupDatabaseBody(BaseModel):
    # 口令仅通过 POST JSON 请求体传递，服务端不保存、不记录
    passphrase: str = ""
    include_credentials: bool = True


@app.post("/api/backup/database")
async def backup_database(body: BackupDatabaseBody | None = None):
    """下载 SQLite 在线热备（兼容无请求体未加密热备；可选口令加密与剔除凭据）。"""
    req = body or BackupDatabaseBody()
    raw_pass = req.passphrase or ""
    if raw_pass:
        try:
            data_portability.validate_passphrase(raw_pass)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    include_cred = bool(req.include_credentials)
    tmpdir = tempfile.mkdtemp(prefix="mailhub-backup-")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    sqlite_name = f"mailhub-backup-{stamp}.sqlite3"
    sqlite_path = os.path.join(tmpdir, sqlite_name)
    try:
        info = await asyncio.to_thread(
            data_portability.create_sqlite_backup,
            sqlite_path,
            include_credentials=include_cred,
        )
        if raw_pass:
            enc_name = sqlite_name + ".enc"
            enc_path = os.path.join(tmpdir, enc_name)
            enc_bytes = await asyncio.to_thread(
                data_portability.encrypt_file,
                sqlite_path,
                enc_path,
                raw_pass,
                fmt="sqlite3",
                filename=sqlite_name,
                include_credentials=include_cred,
            )
            try:
                os.remove(sqlite_path)
            except OSError:
                pass
            serve_path = enc_path
            serve_name = enc_name
            media_type = "application/octet-stream"
            size_bytes = enc_bytes
        else:
            serve_path = sqlite_path
            serve_name = sqlite_name
            media_type = "application/vnd.sqlite3"
            size_bytes = int(info.get("bytes") or 0)
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        logging.getLogger("mailhub").exception("数据库备份失败")
        raise HTTPException(status_code=500, detail="数据库备份失败，请查看服务器日志")
    notes = [f"{size_bytes} 字节"]
    if not include_cred:
        notes.append("已剔除凭据")
    if raw_pass:
        notes.append("已口令加密")
    audit("backup_database", actor="user", tier="A",
          reason=f"下载 SQLite 热备（{'，'.join(notes)}）")
    return FileResponse(
        serve_path,
        filename=serve_name,
        media_type=media_type,
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(shutil.rmtree, tmpdir, True),
    )


# ---------- 自动风险观察（/api/review 保留为兼容别名） ----------

@app.get("/api/review")
async def review_queue(limit: int = 50):
    """展示已由系统自动标记的可疑邮件；这里只读观察，不要求逐封确认。"""
    conn = get_conn()
    rows = conn.execute(
        """SELECT m.id, m.subject, m.sender_addr, m.sender_name, m.date_ts, m.category,
                   m.confidence, m.ai_reason, m.risk_level, m.risk_reasons, m.needs_review,
                   m.governance_ministry, m.governance_source, m.governance_reason,
                   a.name AS account_name, a.color AS account_color
            FROM messages m JOIN accounts a ON a.id=m.account_id
            WHERE m.deleted_ts=0 AND (m.category='可疑' OR m.risk_level IN ('medium','high'))
            ORDER BY (m.risk_level='high') DESC, m.date_ts DESC LIMIT ?""",
        (max(1, min(200, limit)),)).fetchall()
    return [dict(r) for r in rows]


class ResolveBody(BaseModel):
    id: int
    category: str


@app.post("/api/review/resolve")
async def resolve_review(body: ResolveBody):
    """旧客户端兼容端点：人工复核流程已由自动三省六部治理取代。"""
    raise HTTPException(
        status_code=410,
        detail="人工复核已停用，请使用一键三省六部分拣",
    )


# ---------- 验证码看板 ----------

@app.get("/api/otp")
async def otp_list(limit: int = 24):
    conn = get_conn()
    rows = conn.execute(
        """SELECT m.id, m.subject, m.sender_addr, m.sender_name, m.date_ts, m.otp_code,
                  m.risk_level, m.unread, a.name AS account_name, a.color AS account_color, a.email AS account_email
           FROM messages m JOIN accounts a ON a.id=m.account_id
           WHERE m.category='验证码' AND m.otp_code != '' AND m.deleted_ts=0
           ORDER BY m.date_ts DESC LIMIT ?""",
        (max(1, min(100, limit)),),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------- 仪表盘 ----------

# 界面展示的分类：账单按等级拆成两项
DISPLAY_CATEGORIES = [c for cat in rules_mod.CATEGORIES
                      for c in ([f"{t}账单" for t in billing.TIERS] if cat == "账单" else [cat])]


def _display_category(category: str, bill_tier: str) -> str:
    name = governance.display_category(category, bill_tier or "")
    # 尚未定级的旧账单按「重要账单」展示，与分级的保守默认一致
    return "重要账单" if name == "账单" else name


def _overview_sync(now: float | None = None):
    conn = get_conn()
    local_now = datetime.now(sync.TZ) if now is None else datetime.fromtimestamp(now, sync.TZ)
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    # 5 个统计数合成一条查询；空表时 SUM 返回 NULL，统一按 0 处理
    row = conn.execute(
        """SELECT SUM(CASE WHEN deleted_ts=0 THEN 1 ELSE 0 END) AS total,
                  SUM(CASE WHEN unread=1 AND deleted_ts=0 THEN 1 ELSE 0 END) AS unread,
                  SUM(CASE WHEN date_ts >= ? AND deleted_ts=0 THEN 1 ELSE 0 END) AS today,
                  SUM(CASE WHEN date_ts >= ? AND category='验证码' AND deleted_ts=0 THEN 1 ELSE 0 END) AS today_otp,
                  SUM(CASE WHEN unread=1 AND deleted_ts=0
                            AND (category IN ('重要','安全','可疑') OR importance >= 4)
                           THEN 1 ELSE 0 END) AS important_unread
           FROM messages""",
        (day_start, day_start),
    ).fetchone()
    stats = {k: int(row[k] or 0) for k in ("total", "unread", "today", "today_otp",
                                           "important_unread")}
    # 分类分布
    cat_rows = conn.execute(
        "SELECT category, bill_tier, COUNT(*) c FROM messages WHERE deleted_ts=0 "
        "GROUP BY category, bill_tier").fetchall()
    by_category: dict[str, int] = {}
    for r in cat_rows:
        name = _display_category(r["category"], r["bill_tier"])
        by_category[name] = by_category.get(name, 0) + r["c"]
    stats["by_category"] = by_category
    # 近 14 天每日邮件量（按分类堆叠）：一条查询取出全部日期，再在 Python 里分桶
    start = day_start - 13 * 86400
    end = day_start + 86400
    buckets: list[dict[str, int]] = [{} for _ in range(14)]
    for r in conn.execute(
            """SELECT CAST((date_ts - ?) / 86400 AS INTEGER) AS d, category, bill_tier, COUNT(*) AS c
               FROM messages
               WHERE date_ts >= ? AND date_ts < ? AND deleted_ts = 0
               GROUP BY d, category, bill_tier""",
            (start, start, end)).fetchall():
        d = int(r["d"])
        if not 0 <= d < 14:
            continue
        name = _display_category(r["category"], r["bill_tier"])
        buckets[d][name] = buckets[d].get(name, 0) + r["c"]
    days = []
    daily = []
    for i in range(13, -1, -1):
        d0 = day_start - i * 86400
        label = datetime.fromtimestamp(d0, sync.TZ).strftime("%m-%d")
        days.append(label)
        row_d = {"day": label}
        row_d.update(buckets[13 - i])   # 只出现当天有邮件的分类，不补 0
        daily.append(row_d)
    # 重要邮件（未读优先）
    important = conn.execute(
        """SELECT m.id, m.subject, m.sender_addr, m.date_ts, m.category, m.bill_tier, m.importance,
                  m.summary, m.unread, a.name AS account_name, a.color AS account_color
           FROM messages m JOIN accounts a ON a.id=m.account_id
           WHERE m.deleted_ts=0 AND (m.category IN ('重要','安全','可疑') OR m.importance >= 4)
           ORDER BY m.unread DESC, m.date_ts DESC LIMIT 8""").fetchall()
    # 最新晨报
    digest = conn.execute("SELECT day, content, created_ts FROM digests ORDER BY day DESC LIMIT 1").fetchone()
    return {
        "stats": stats,
        "days": days,
        "daily": daily,
        "categories": DISPLAY_CATEGORIES,
        "important": [dict(r) for r in important],
        "digest": dict(digest) if digest else None,
        "ai_enabled": ai.ai_config()["enabled"],
    }


@app.get("/api/overview")
async def overview():
    return await asyncio.to_thread(_overview_sync)


# ---------- 摘要 ----------

@app.get("/api/digests")
async def list_digests(limit: int = 7):
    conn = get_conn()
    rows = conn.execute("SELECT day, content, created_ts FROM digests ORDER BY day DESC LIMIT ?",
                        (min(30, max(1, limit)),)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/digest/generate")
async def gen_digest():
    if not ai.ai_config()["enabled"]:
        raise HTTPException(status_code=400, detail="AI 未启用，请先在设置中配置")
    try:
        content = await asyncio.to_thread(sync.generate_digest, True)
        return {"ok": True, "content": content}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"生成失败: {str(e)[:200]}")


async def _run_governance_api(trigger: str, since_days: int = 0):
    result = await asyncio.to_thread(
        governance.run_governance, limit=0, trigger=trigger, since_days=since_days
    )
    # 裁决后才推送重要/安全新邮件；推送条目不随接口返回
    sync.push_alerts(result.pop("alerts", None))
    if result.get("busy"):
        raise HTTPException(status_code=409, detail="已有自动分拣任务正在运行")
    return result


@app.post("/api/ai/classify-now")
async def classify_now():
    """旧入口兼容别名；AI 未启用时也会完成本地规则与安全治理。"""
    return await _run_governance_api("legacy-ai-button")


@app.get("/api/governance/status")
async def governance_status():
    # 状态查询要统计全部待治理邮件，放到工作线程执行，避免阻塞事件循环
    return await asyncio.to_thread(governance.governance_status)


@app.get("/api/governance/runs")
async def governance_runs(limit: int = 20):
    """返回最近的三省六部治理运行历史，供安全中心可视化回溯。"""
    conn = get_conn()
    cap = max(1, min(100, int(limit or 20)))
    rows = conn.execute(
        "SELECT * FROM governance_runs ORDER BY id DESC LIMIT ?", (cap,),
    ).fetchall()
    items = []
    for r in rows:
        item = dict(r)
        for key in ("ministry_counts", "category_counts"):
            try:
                item[key] = json.loads(item.get(key) or "{}")
            except (TypeError, json.JSONDecodeError):
                item[key] = {}
        item["ministry_counts"] = {
            m: int(item["ministry_counts"].get(m, 0)) for m in governance.MINISTRIES
        }
        started = float(item.get("started_ts") or 0)
        finished = float(item.get("finished_ts") or 0)
        item["duration_sec"] = round(max(0.0, finished - started), 2) if finished and started else 0.0
        items.append(item)
    return {"items": items}


class GovernanceRunBody(BaseModel):
    # 0 = 只处理待分拣的邮件；1-90 = 重新分拣最近这些天的全部邮件
    days: int = Field(default=0, ge=0, le=90)


@app.post("/api/governance/run")
async def governance_run(body: GovernanceRunBody | None = None):
    """一键执行完整自动治理，不删除、转发、回复或访问邮件中的外部内容。"""
    days = body.days if body else 0
    try:
        return await _run_governance_api("user-resort" if days else "user-one-click", since_days=days)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"自动分拣失败：{str(e)[:200]}")


# ---------- 设置 ----------

class SettingsBody(BaseModel):
    ai_enabled: bool | None = None
    ai_base_url: str | None = None
    ai_key: str | None = None
    ai_model: str | None = None
    ai_send_body: bool | None = None
    ai_scope: str | None = None             # all / uncertain / other
    ai_backfill_days: int | None = None     # 0 = 不限
    clean_otp_days: int | None = None
    clean_server: bool | None = None
    clean_bill_minor_days: int | None = None
    sync_read_state: bool | None = None      # 已读状态双向同步，默认关闭
    imap_idle_enabled: bool | None = None    # 实验性 IMAP IDLE 只读唤醒，默认关闭
    bill_amount_threshold: float | None = None
    bill_routine_count: int | None = None
    bill_auto_renew: str | None = None      # 重要 / 一般
    bill_refund: str | None = None          # 重要 / 一般
    digest_hour: int | None = None
    old_password: str | None = None
    new_password: str | None = None
    notify_bark_url: str | None = None
    clear_notify_bark: bool | None = None
    notify_tg_token: str | None = None
    clear_notify_tg_token: bool | None = None
    notify_tg_chat: str | None = None
    notify_onepush_config: str | None = None    # Onepush YAML；留空不修改
    clear_notify_onepush: bool | None = None
    notify_important: bool | None = None
    notify_otp: bool | None = None
    body_keep_days: int | None = None
    google_oauth_client_id: str | None = None
    google_oauth_client_secret: str | None = None
    clear_google_oauth_client_secret: bool | None = None
    microsoft_oauth_client_id: str | None = None
    microsoft_oauth_client_secret: str | None = None
    clear_microsoft_oauth_client_secret: bool | None = None


@app.get("/api/settings")
async def get_settings():
    cfg = ai.ai_config()
    google_oauth = oauth_auth.browser_config_info("gmail")
    microsoft_oauth = oauth_auth.browser_config_info("outlook")
    # Bark 地址里带设备 key，只回显是否已设置和主机名
    notify_cfg = notify._cfg()
    bark_url = notify_cfg["bark_url"]
    try:
        bark_host = urlparse(bark_url).hostname or ""
    except ValueError:
        bark_host = ""
    return {
        "ai_enabled": cfg["enabled"],
        "ai_base_url": cfg["base_url"],
        "ai_key_set": bool(cfg["api_key"]),
        "ai_model": cfg["model"],
        "ai_send_body": cfg["send_body"],
        "ai_scope": cfg["scope"],
        "ai_backfill_days": cfg["backfill_days"],
        "clean_otp_days": settings_schema.get_int("clean_otp_days"),
        "clean_server": settings_schema.get_bool("clean_server"),
        "sync_read_state": sync.read_state_sync_enabled(),
        "imap_idle_enabled": settings_schema.get_bool("imap_idle_enabled"),
        "clean_bill_minor_days": settings_schema.get_int("clean_bill_minor_days"),
        "bill_amount_threshold": float(get_setting("bill_amount_threshold", "")
                                       or billing.DEFAULTS["amount_threshold"]),
        "bill_routine_count": int(get_setting("bill_routine_count", "")
                                  or billing.DEFAULTS["routine_count"]),
        "bill_auto_renew": get_setting("bill_auto_renew", "") or billing.DEFAULTS["auto_renew"],
        "bill_refund": get_setting("bill_refund", "") or billing.DEFAULTS["refund"],
        "digest_hour": settings_schema.get_int("digest_hour"),
        "notify_bark_set": bool(bark_url),
        "notify_bark_host": bark_host,
        "notify_tg_token_set": bool(notify_cfg["tg_token"]),
        "notify_tg_chat": settings_schema.get_str("notify_tg_chat"),
        # Onepush 配置含令牌，只返回是否已设置和服务商名
        "notify_onepush_set": bool(get_setting(notify.ONEPUSH_SETTING, "")),
        "notify_onepush_provider": notify.onepush_provider(
            decrypt(get_setting(notify.ONEPUSH_SETTING, ""))),
        "notify_important": settings_schema.get_bool("notify_important"),
        "notify_otp": settings_schema.get_bool("notify_otp"),
        "body_keep_days": settings_schema.get_int("body_keep_days"),
        "google_oauth_configured": google_oauth["configured"],
        "google_oauth_source": google_oauth["source"],
        "google_oauth_client_id": google_oauth["client_id"],
        "google_oauth_client_secret_set": google_oauth["secret_set"],
        "google_oauth_callback_url": google_oauth["callback_url"],
        "google_oauth_configuration_error": google_oauth["configuration_error"],
        "microsoft_oauth_configured": microsoft_oauth["configured"],
        "microsoft_oauth_device_configured": bool(oauth_auth._device_client_id()),
        "microsoft_oauth_source": microsoft_oauth["source"],
        "microsoft_oauth_client_id": microsoft_oauth["client_id"],
        "microsoft_oauth_client_secret_set": microsoft_oauth["secret_set"],
        "microsoft_oauth_callback_url": microsoft_oauth["callback_url"],
    }


def _validate_oauth_settings(body: SettingsBody, *, prefix: str, provider: str,
                             label: str) -> tuple[str | None, str | None, bool]:
    """只校验某个服务商的 OAuth 客户端配置，不写任何设置。

    返回 (新的 Client ID 或 None 表示不改, 新的 Secret 或 None 表示不改, 是否清除 Secret)。
    校验不过直接抛 400，调用方因此可以先校验完所有服务商再统一写入。
    """
    client_id = getattr(body, f"{prefix}_oauth_client_id")
    client_secret = getattr(body, f"{prefix}_oauth_client_secret")
    clear_secret = bool(getattr(body, f"clear_{prefix}_oauth_client_secret"))
    new_id = None
    if client_id is not None:
        new_id = client_id.strip()
        if len(new_id) > 500:
            raise HTTPException(status_code=400, detail=f"{label} Client ID 过长")
        identity_error = oauth_auth.oauth_client_identity_error(provider, new_id)
        if new_id and identity_error:
            raise HTTPException(status_code=400, detail=identity_error)
    new_secret = None
    if not clear_secret and client_secret:
        new_secret = client_secret.strip()
        if len(new_secret) > 2000:
            raise HTTPException(status_code=400, detail=f"{label} Client Secret 过长")
    return new_id, new_secret, clear_secret


def _apply_oauth_settings(*, prefix: str, provider: str, label: str,
                          client_id: str | None, client_secret: str | None,
                          clear_secret: bool):
    """写入已经通过 _validate_oauth_settings 校验的 OAuth 客户端配置。"""
    if client_id is not None:
        old_id = get_setting(f"{prefix}_oauth_client_id", "").strip()
        set_setting(f"{prefix}_oauth_client_id", client_id)
        if old_id and old_id != client_id:
            conn = get_conn()
            conn.execute(
                """UPDATE accounts SET oauth_reauth_required=1,
                   last_error=?
                   WHERE provider=? AND auth_type='oauth' AND oauth_client_id=?""",
                (f"{label} OAuth 客户端配置已变化，请重新登录", provider, old_id),
            )
            conn.commit()
    if clear_secret:
        set_setting(f"{prefix}_oauth_client_secret_enc", "")
    elif client_secret is not None:
        set_setting(f"{prefix}_oauth_client_secret_enc", encrypt(client_secret))


@app.put("/api/settings")
async def put_settings(body: SettingsBody, request: Request = None):
    # 先校验密码，避免密码错误时其他设置已被部分保存
    if body.new_password is not None:
        if not await asyncio.to_thread(verify_password, body.old_password or "", get_setting("admin_hash")):
            raise HTTPException(status_code=400, detail="原密码错误")
        if len(body.new_password) < 8:
            raise HTTPException(status_code=400, detail="新密码至少 8 位")
    if body.ai_scope is not None and body.ai_scope not in ai.AI_SCOPES:
        raise HTTPException(status_code=400, detail="AI 判定范围必须是 all / uncertain / other")
    for value in (body.bill_auto_renew, body.bill_refund):
        if value is not None and value not in billing.TIERS:
            raise HTTPException(status_code=400, detail="账单等级只能是「重要」或「一般」")
    onepush_text = (body.notify_onepush_config or "").strip()
    if onepush_text and not body.clear_notify_onepush:
        try:
            notify.validate_onepush_config(onepush_text)
        except notify.OnepushConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ImportError as exc:
            raise HTTPException(status_code=400,
                                detail="服务器未安装 onepush/PyYAML，请先 pip install -r requirements.txt") from exc
    # 推送凭据也是设置：先校验，校验不过时一条设置都不会写入
    bark_url = (body.notify_bark_url or "").strip()
    if bark_url and not body.clear_notify_bark:
        if not bark_url.lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400,
                                detail="Bark 推送地址必须以 http:// 或 https:// 开头")
        if len(bark_url) > 500:
            raise HTTPException(status_code=400, detail="Bark 推送地址过长（上限 500 字符）")
    tg_token = (body.notify_tg_token or "").strip()
    # OAuth 客户端配置：两个服务商都校验通过后再依次写入，避免只存了一半
    google_settings = _validate_oauth_settings(body, prefix="google", provider="gmail",
                                               label="Google")
    microsoft_settings = _validate_oauth_settings(body, prefix="microsoft", provider="outlook",
                                                  label="Microsoft")
    _apply_oauth_settings(prefix="google", provider="gmail", label="Google",
                          client_id=google_settings[0], client_secret=google_settings[1],
                          clear_secret=google_settings[2])
    _apply_oauth_settings(prefix="microsoft", provider="outlook", label="Microsoft",
                          client_id=microsoft_settings[0], client_secret=microsoft_settings[1],
                          clear_secret=microsoft_settings[2])
    if body.new_password is not None:
        new_hash = await asyncio.to_thread(hash_password, body.new_password)
        set_setting("admin_hash", new_hash)
        _remove_initial_password_file()
        # 改密码让所有旧会话失效，当前设备换发新会话继续使用
        token, source = _request_token(request)
        orig_client, orig_label = "web", ""
        info = sessions.describe(token)
        if info:
            orig_client = info["client"]
            orig_label = info["label"]
        count = sessions.revoke_all_sessions()
        new_session = sessions.create_session(client=orig_client, label=orig_label)
        audit("change_password", actor="user", tier="A",
              reason=f"修改管理密码，吊销 {count} 个会话")
    if body.ai_enabled is not None:
        set_setting("ai_enabled", "1" if body.ai_enabled else "0")
    if body.ai_base_url is not None:
        set_setting("ai_base_url", body.ai_base_url.strip())
    if body.ai_key:
        set_setting("ai_key_enc", encrypt(body.ai_key.strip()))
    if body.ai_model is not None:
        set_setting("ai_model", body.ai_model.strip())
    if body.ai_send_body is not None:
        set_setting("ai_send_body", "1" if body.ai_send_body else "0")
    if body.ai_scope is not None:
        set_setting("ai_scope", body.ai_scope)
    if body.ai_backfill_days is not None:
        set_setting("ai_backfill_days", str(min(365, max(0, body.ai_backfill_days))))
    # 普通设置按 settings_schema 的表写入：类型、范围与编码只在那里定义一次
    for key in settings_schema.PLAIN_KEYS:
        value = getattr(body, key)
        if value is not None:
            set_setting(key, settings_schema.encode(key, value))
    # 推送凭据只存加密键，旧明文键顺手清掉；clear 优先于同一请求里的新值
    if body.clear_notify_bark or bark_url:
        conn = get_conn()
        set_setting(notify.BARK_SETTING, encrypt("" if body.clear_notify_bark else bark_url))
        conn.execute("DELETE FROM settings WHERE k=?", (notify.BARK_LEGACY_SETTING,))
        conn.commit()
    if body.clear_notify_tg_token or tg_token:
        conn = get_conn()
        set_setting(notify.TG_TOKEN_SETTING,
                    encrypt("" if body.clear_notify_tg_token else tg_token))
        conn.execute("DELETE FROM settings WHERE k=?", (notify.TG_TOKEN_LEGACY_SETTING,))
        conn.commit()
    if body.clear_notify_onepush:
        set_setting(notify.ONEPUSH_SETTING, "")
    elif onepush_text:
        set_setting(notify.ONEPUSH_SETTING, encrypt(onepush_text))
    bill_changed = False
    for key, value in (
        ("bill_amount_threshold", None if body.bill_amount_threshold is None
         else f"{min(1_000_000.0, max(0.0, body.bill_amount_threshold)):g}"),
        ("bill_routine_count", None if body.bill_routine_count is None
         else str(min(1000, max(0, body.bill_routine_count)))),
        ("bill_auto_renew", body.bill_auto_renew),
        ("bill_refund", body.bill_refund),
    ):
        if value is not None and value != get_setting(key, ""):
            set_setting(key, value)
            bill_changed = True
    if bill_changed:
        # 策略变了：按已存的交易画像重新定级（不调用 AI，用户手动设定的不动）。
        # 重新定级要扫全部账单并逐条回写，放到工作线程；上面每条 set_setting 都已
        # commit，工作线程自己的连接能看到这些改动。
        await asyncio.to_thread(_retier_bills_sync)
    if body.imap_idle_enabled is not None:
        await asyncio.to_thread(imap_idle.manager.reconcile)
    if body.new_password is not None:
        if source == "bearer":
            return {"ok": True, **_token_payload(new_session)}
        # 当前设备换发新会话继续使用；其他设备的会话已在上面全部吊销
        response = JSONResponse({"ok": True})
        _set_session_cookie(response, new_session, request)
        return response
    return {"ok": True}


@app.get("/api/ai/models")
async def ai_models():
    try:
        return await asyncio.to_thread(ai.list_models)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"获取模型失败: {str(e)[:150]}")


@app.post("/api/ai/test")
async def ai_test():
    try:
        reply = await asyncio.to_thread(
            ai.chat, [{"role": "user", "content": "回复两个字：正常"}], 20)
        return {"ok": True, "reply": reply.strip()[:50]}
    except Exception as e:
        return {"ok": False, "msg": str(e)[:200]}


class NotifyTestBody(BaseModel):
    # 设置页里尚未保存的 Onepush 配置；为空时测试已保存的全部通道
    onepush_config: str = ""


@app.post("/api/notify/test")
async def notify_test(body: NotifyTestBody | None = None):
    try:
        msg = await asyncio.to_thread(notify.test_push, (body.onepush_config if body else ""))
        return {"ok": True, "msg": msg}
    except Exception as e:
        return {"ok": False, "msg": str(e)[:200]}


# ---------- 自定义规则 ----------

class RuleBody(BaseModel):
    name: str = ""
    field: str            # subject / sender / body
    pattern: str
    category: str
    priority: int = 100
    enabled: bool = True
    match_mode: str = "regex"   # regex | contains（普通关键词包含，保存时自动转义为正则）


class RulePreviewBody(BaseModel):
    field: str
    pattern: str
    category: str
    match_mode: str = "regex"
    limit: int = 500


def _normalize_rule_pattern(pattern: str, match_mode: str = "regex") -> tuple[str, re.Pattern]:
    raw = (pattern or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="匹配内容不能为空")
    if len(raw) > 300:
        raise HTTPException(status_code=400, detail="匹配模式过长（上限 300 字符）")
    mode = (match_mode or "regex").strip().lower()
    if mode not in ("regex", "contains"):
        raise HTTPException(status_code=400, detail="match_mode 必须是 regex 或 contains")
    compiled_str = re.escape(raw) if mode == "contains" else raw
    try:
        compiled = re.compile(compiled_str, re.I)
    except re.error as e:
        raise HTTPException(status_code=400, detail=f"正则不合法: {e}")
    if mode == "regex" and not rules_mod.is_safe_pattern(compiled_str):
        raise HTTPException(
            status_code=400,
            detail="正则过于复杂（检测到嵌套量词），可能造成过度回溯；请改用「包含关键词」或简化正则",
        )
    return compiled_str, compiled


@app.get("/api/rules")
async def list_rules():
    conn = get_conn()
    return [dict(r) for r in conn.execute("SELECT * FROM rules ORDER BY priority, id").fetchall()]


@app.post("/api/rules/preview")
async def preview_rule(body: RulePreviewBody):
    """规则模拟器：只读扫描本地最近邮件，预览命中数量、分类变更与样例，不修改数据库。"""
    if body.field not in ("subject", "sender", "body"):
        raise HTTPException(status_code=400, detail="field 必须是 subject/sender/body")
    if body.category not in rules_mod.CATEGORIES:
        raise HTTPException(status_code=400, detail="非法分类")
    pattern_str, compiled = _normalize_rule_pattern(body.pattern, body.match_mode)
    cap = max(10, min(1000, int(body.limit or 500)))

    def _run_preview():
        conn = get_conn()
        col_sql = ("substr(body_text, 1, 3000) AS body_text"
                   if body.field == "body" else "'' AS body_text")
        rows = conn.execute(
            f"""SELECT id, subject, sender_addr, category, bill_tier, risk_level, date_ts, {col_sql}
                FROM messages WHERE deleted_ts=0 ORDER BY date_ts DESC, id DESC LIMIT ?""",
            (cap,),
        ).fetchall()
        matched = would_change = skipped_risky = 0
        samples = []
        for r in rows:
            target = (r["subject"] if body.field == "subject"
                      else r["sender_addr"] if body.field == "sender"
                      else r["body_text"]) or ""
            if not compiled.search(target):
                continue
            matched += 1
            protected_risk = (r["risk_level"] or "") in ("medium", "high") or r["category"] == "可疑"
            if protected_risk:
                skipped_risky += 1
            elif r["category"] != body.category:
                would_change += 1
            if len(samples) < 15:
                samples.append({
                    "id": r["id"],
                    "subject": r["subject"] or "(无主题)",
                    "sender_addr": r["sender_addr"] or "",
                    "current_category": _display_category(r["category"], r["bill_tier"]),
                    "target_category": body.category,
                    "changed": (not protected_risk) and (r["category"] != body.category),
                    "skipped_risky": protected_risk,
                    "date_ts": r["date_ts"],
                })
        return {
            "ok": True,
            "regex": pattern_str,
            "scanned": len(rows),
            "matched": matched,
            "would_change": would_change,
            "skipped_risky": skipped_risky,
            "samples": samples,
        }

    return await asyncio.to_thread(_run_preview)


APPLY_RULES_MAX_UPDATES = message_ops.SQL_CHUNK


class ApplyRulesBody(BaseModel):
    batch: bool = False


@app.post("/api/rules/apply")
async def apply_custom_rules(body: ApplyRulesBody | None = None):
    """把已启用的自定义规则应用到现有本地邮件（不覆写中高风险/可疑邮件），支持受控可撤销回滚。"""
    allow_batch = bool(body and body.batch)

    def _run_apply():
        conn = get_conn()
        custom = rules_mod.load_custom_rules(conn)
        if not custom:
            return {
                "ok": True,
                "scanned": 0,
                "updated": 0,
                "skipped_risky": 0,
                "remaining": 0,
                "reversible": False,
            }
        compiled = []
        for r in custom:
            if not rules_mod.is_safe_pattern(r["pattern"]):
                continue
            try:
                compiled.append((r["field"], re.compile(r["pattern"], re.I), r["category"]))
            except re.error:
                continue
        rows = conn.execute(
            """SELECT id, subject, sender_addr, substr(body_text, 1, 3000) AS body_scan,
                      category, otp_code, importance, confidence, needs_review,
                      governance_source, governance_reason, governance_version,
                      governance_ministry, governance_action, governance_ts,
                      risk_level, risk_reasons, template_key,
                      bill_tier, bill_facets, bill_tier_locked
               FROM messages WHERE deleted_ts=0 ORDER BY date_ts DESC, id DESC"""
        ).fetchall()
        skipped_risky = 0
        pending_changes: list[tuple[dict, str]] = []
        for r in rows:
            hit_cat = ""
            for field, pat, cat in compiled:
                target = (r["subject"] if field == "subject"
                          else r["sender_addr"] if field == "sender"
                          else r["body_scan"]) or ""
                if pat.search(target):
                    hit_cat = cat
                    break
            if not hit_cat:
                continue
            if (r["risk_level"] or "") in ("medium", "high") or r["category"] == "可疑":
                skipped_risky += 1
                continue
            if hit_cat == r["category"]:
                continue
            pending_changes.append((dict(r), hit_cat))

        total_pending = len(pending_changes)
        if total_pending > APPLY_RULES_MAX_UPDATES and not allow_batch:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"匹配待更新邮件共 {total_pending} 封，超过单次可撤销上限"
                    f"（{APPLY_RULES_MAX_UPDATES} 封），未执行修改；请收窄规则或分批应用"
                ),
            )

        selected = pending_changes[:APPLY_RULES_MAX_UPDATES] if allow_batch else pending_changes
        remaining = max(0, total_pending - len(selected))
        now_ts = time.time()
        updated_ids: list[int] = []
        prev_items: list[dict] = []
        touched_bill = False
        for r, hit_cat in selected:
            prev_items.append({
                "id": int(r["id"]),
                "category": r["category"],
                "otp_code": r["otp_code"] or "",
                "importance": int(r["importance"] or 0),
                "confidence": float(r["confidence"] or 0),
                "needs_review": int(r["needs_review"] or 0),
                "governance_source": r["governance_source"] or "",
                "governance_reason": r["governance_reason"] or "",
                "governance_version": r["governance_version"] or "",
                "governance_ministry": r["governance_ministry"] or "",
                "governance_action": r["governance_action"] or "",
                "governance_ts": float(r["governance_ts"] or 0),
                "risk_level": r["risk_level"] or "none",
                "risk_reasons": r["risk_reasons"] or "",
                "template_key": r["template_key"] or "",
                "bill_tier": r["bill_tier"] or "",
                "bill_facets": r["bill_facets"] or "{}",
                "bill_tier_locked": int(r["bill_tier_locked"] or 0),
            })
            otp = (rules_mod.extract_otp(r["subject"] or "", r["body_scan"] or "")
                   if hit_cat == "验证码" else (r["otp_code"] or ""))
            if hit_cat == "账单":
                touched_bill = True
            conn.execute(
                """UPDATE messages
                   SET category=?, otp_code=?, importance=?, confidence=?, needs_review=0,
                       governance_version=?, governance_ministry=?, governance_action='label_only',
                       governance_source='rule', governance_reason='自定义规则重算命中', governance_ts=?,
                       bill_tier=CASE WHEN ?='账单'
                           THEN (CASE WHEN category='账单' THEN bill_tier ELSE '' END)
                           ELSE '' END,
                       bill_tier_locked=CASE WHEN ?='账单'
                           THEN (CASE WHEN category='账单' THEN bill_tier_locked ELSE 0 END)
                           ELSE 0 END,
                       bill_facets=CASE WHEN ?='账单'
                           THEN (CASE WHEN category='账单' THEN bill_facets ELSE '{}' END)
                           ELSE '{}' END
                   WHERE id=?""",
                (hit_cat, otp, governance._default_importance(hit_cat), rules_mod.CONF_USER_RULE,
                 governance.VERSION, _ministry_for_category(hit_cat), now_ts,
                 hit_cat, hit_cat, hit_cat, r["id"]),
            )
            updated_ids.append(int(r["id"]))
        if touched_bill and updated_ids:
            governance.retier_bills(conn, only_missing=True)
        conn.commit()
        undo_payload = {"items": prev_items} if prev_items else None
        reason = f"应用自定义规则：扫描 {len(rows)} 封，更新 {len(updated_ids)} 封"
        if skipped_risky:
            reason += f"（跳过 {skipped_risky} 封风险/可疑邮件）"
        if remaining:
            reason += f"（分批执行，剩余 {remaining} 封）"
        audit_id = audit(
            "apply_rules", actor="user", tier="A", target_ids=updated_ids,
            reason=reason, allowed=True, reversible=undo_payload is not None,
            undo_payload=undo_payload,
        )
        return {
            "ok": True,
            "scanned": len(rows),
            "updated": len(updated_ids),
            "skipped_risky": skipped_risky,
            "remaining": remaining,
            "audit_id": audit_id,
            "reversible": undo_payload is not None,
        }

    return await asyncio.to_thread(_run_apply)


@app.post("/api/rules")
async def create_rule(body: RuleBody):
    if body.field not in ("subject", "sender", "body"):
        raise HTTPException(status_code=400, detail="field 必须是 subject/sender/body")
    if body.category not in rules_mod.CATEGORIES:
        raise HTTPException(status_code=400, detail="非法分类")
    pattern_str, _ = _normalize_rule_pattern(body.pattern, body.match_mode)
    priority = max(1, min(10000, int(body.priority or 100)))
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO rules(name, field, pattern, category, priority, enabled) VALUES(?,?,?,?,?,?)",
        (body.name.strip()[:80], body.field, pattern_str, body.category, priority, int(body.enabled)),
    )
    conn.commit()
    return {"ok": True, "id": cur.lastrowid, "pattern": pattern_str}


@app.put("/api/rules/{rule_id}")
async def update_rule(rule_id: int, body: RuleBody):
    if body.field not in ("subject", "sender", "body"):
        raise HTTPException(status_code=400, detail="field 必须是 subject/sender/body")
    if body.category not in rules_mod.CATEGORIES:
        raise HTTPException(status_code=400, detail="非法分类")
    pattern_str, _ = _normalize_rule_pattern(body.pattern, body.match_mode)
    priority = max(1, min(10000, int(body.priority or 100)))
    conn = get_conn()
    cur = conn.execute(
        """UPDATE rules SET name=?, field=?, pattern=?, category=?, priority=?, enabled=?
           WHERE id=?""",
        (body.name.strip()[:80], body.field, pattern_str, body.category, priority,
         int(body.enabled), rule_id),
    )
    if cur.rowcount == 0:
        conn.rollback()
        raise HTTPException(status_code=404, detail="规则不存在")
    conn.commit()
    return {"ok": True, "id": rule_id, "pattern": pattern_str}


@app.delete("/api/rules/{rule_id}")
async def delete_rule(rule_id: int):
    conn = get_conn()
    conn.execute("DELETE FROM rules WHERE id=?", (rule_id,))
    conn.commit()
    return {"ok": True}


# ---------- 静态资源 ----------

app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
_VENDOR_DIR = os.path.realpath(os.path.join(BASE_DIR, "static", "vendor"))


@app.get("/vendor/{asset_path:path}")
async def vendor_asset(asset_path: str):
    """提供可选的第三方静态资源；目录未打包或文件缺失时返回干净的 404，避免 500 报错。"""
    if not asset_path or not os.path.isdir(_VENDOR_DIR):
        raise HTTPException(status_code=404, detail="Not Found")
    candidate = os.path.realpath(os.path.join(_VENDOR_DIR, asset_path))
    if not candidate.startswith(_VENDOR_DIR + os.sep) or not os.path.isfile(candidate):
        raise HTTPException(status_code=404, detail="Not Found")
    return FileResponse(candidate)


@app.get("/")
async def index():
    return FileResponse(os.path.join(BASE_DIR, "static", "index.html"))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8018)
