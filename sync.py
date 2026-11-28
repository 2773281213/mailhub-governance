"""后台同步引擎：定时拉取各账户新邮件 → 规则分类 → AI 补充分类 → 每日摘要 / 自动清理"""
import json
import os
import threading
import time
import traceback
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import ai
import billing
import connectors
import governance
import mail_client
import message_ops
import notify
import oauth_auth
import rules
import security_scan
import settings_schema
from db import audit, get_conn, get_setting, set_setting
from security import decrypt


def _resolve_tz(name: str) -> tuple[str, ZoneInfo]:
    """解析 MAILHUB_TZ：留空用上海，无效名称警告一次并回退上海。"""
    candidate = (name or "").strip()
    if not candidate:
        candidate = "Asia/Shanghai"
    try:
        return candidate, ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError):
        print(f"[MailHub] 无效的时区 MAILHUB_TZ={name!r}，已回退到 Asia/Shanghai", flush=True)
        return "Asia/Shanghai", ZoneInfo("Asia/Shanghai")


TZ_NAME, TZ = _resolve_tz(os.environ.get("MAILHUB_TZ", "").strip())

# account_id -> {"state": idle|syncing|error, "msg": str, "ts": float, "new": int}
STATUS: dict = {}
_status_lock = threading.Lock()
_sync_locks: dict = {}          # 防止同一账户并发同步
_force_queue: set = set()       # 手动触发的账户 id
_force_lock = threading.Lock()
# account_id -> {"failures": int, "next_ts": float}，仅影响自动轮询，手动触发立即清空
_FAIL_BACKOFF: dict[int, dict] = {}
FAIL_BACKOFF_BASE = 120         # 第 2 次起连续失败退避基数（秒）
FAIL_BACKOFF_MAX = 3600         # 最长退避 1 小时


def _record_sync_success(acc_id: int):
    with _status_lock:
        _FAIL_BACKOFF.pop(int(acc_id), None)


def _record_sync_failure(acc_id: int, now: float | None = None):
    now = time.time() if now is None else now
    acc_id = int(acc_id)
    with _status_lock:
        prev = _FAIL_BACKOFF.get(acc_id)
        failures = (prev["failures"] if prev else 0) + 1
        delay = 0 if failures < 2 else min(FAIL_BACKOFF_MAX, FAIL_BACKOFF_BASE * (2 ** (failures - 2)))
        _FAIL_BACKOFF[acc_id] = {"failures": failures, "next_ts": now + delay}


def _in_backoff(acc_id: int, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    with _status_lock:
        info = _FAIL_BACKOFF.get(int(acc_id))
        return bool(info and info["next_ts"] > now)


def _set_status(acc_id: int, state: str, msg: str = "", new: int = 0):
    with _status_lock:
        STATUS[acc_id] = {"state": state, "msg": msg, "ts": time.time(), "new": new}


def get_status() -> dict:
    with _status_lock:
        out = {}
        for k, v in STATUS.items():
            entry = dict(v)
            bf = _FAIL_BACKOFF.get(int(k))
            if bf and bf["failures"] >= 2:
                entry["failures"] = bf["failures"]
                entry["next_retry_ts"] = bf["next_ts"]
            out[str(k)] = entry
        return out


def forget_account(acc_id: int):
    """账户删除后清掉它的同步状态、退避记录、并发锁和待处理的手动同步请求。"""
    acc_id = int(acc_id)
    with _status_lock:
        STATUS.pop(acc_id, None)
        _FAIL_BACKOFF.pop(acc_id, None)
    _sync_locks.pop(acc_id, None)
    with _force_lock:
        _force_queue.discard(acc_id)


def _is_syncing(acc_id: int) -> bool:
    """账户当前是否有同步在跑：只读锁状态，不创建新锁。"""
    lock = _sync_locks.get(acc_id)
    return bool(lock is not None and lock.locked())


def _account_exists(conn, acc_id: int) -> bool:
    """账户是否仍然存在：同步期间用户可能已经把它删掉。

    查询本身失败（例如数据库忙、被锁）时返回 True：宁可保留状态，也不要把真实
    存在的账户从 STATUS 里抹掉，否则用户看不到该账户的错误原因。
    """
    try:
        row = conn.execute("SELECT 1 FROM accounts WHERE id=?", (acc_id,)).fetchone()
    except Exception:
        return True
    return row is not None


def _is_duplicate(conn, acc_id: int, msg_id: str) -> bool:
    """跨账户 Message-ID 判重。

    同账户内靠 UNIQUE(account_id, uid) 已能拦住重复拉取；这里解决的是
    「A 邮箱转发到 B 邮箱」时同一封信在两个账户各存一份的问题——
    仅当已存在的那条属于**其他**账户时才判为重复，避免误伤本账户重同步。
    """
    if not msg_id:
        return False
    row = conn.execute(
        "SELECT account_id FROM messages WHERE msg_id=? LIMIT 1", (msg_id,)).fetchone()
    return bool(row) and row["account_id"] != acc_id


def resolve_secret(acc: dict) -> str:
    """取得可用登录凭据：密码直接解密；OAuth 按服务商刷新。"""
    if acc["auth_type"] != "oauth":
        return decrypt(acc["secret_enc"])
    return oauth_auth.resolve_oauth_access_token(acc)


SERVER_ACTIONS = ("delete", "read", "unread")


def apply_server_action(message_ids: list[int], action: str) -> tuple[list[int], list[str]]:
    """把动作按账户分组回放到 IMAP，返回 (服务器确认成功的本地 id, 错误)。

    在调用线程内取自己的 SQLite 连接：get_conn() 是线程本地的，
    不能把别的线程（例如 asyncio 事件循环）的连接传进来。
    """
    if action not in SERVER_ACTIONS:
        raise ValueError(f"不支持的服务器动作 {action}")
    if not message_ids:
        return [], []
    conn = get_conn()
    # 分块查询：几万封邮件的 id 列表会超过 SQLite 一条语句的绑定参数上限。
    # chunk_ids 去重升序后再分块，合并结果与单条 `id IN (...)` 相同（按 id 升序）。
    rows: list = []
    for chunk in message_ops.chunk_ids(message_ids):
        ph = ",".join("?" * len(chunk))
        rows.extend(conn.execute(
            f"SELECT id, account_id, uid FROM messages WHERE id IN ({ph})", chunk
        ).fetchall())
    by_acc: dict[int, list[tuple[int, int]]] = {}
    errors: list[str] = []
    for r in rows:
        if r["uid"] <= 0:
            # UIDVALIDITY 变化后解绑的旧记录，在服务器上已没有对应 UID
            errors.append(f"邮件{r['id']}: 服务器上已找不到对应邮件")
            continue
        by_acc.setdefault(r["account_id"], []).append((r["id"], r["uid"]))

    succeeded: list[int] = []
    for acc_id, items in by_acc.items():
        sess = None
        try:
            acc_row = conn.execute("SELECT * FROM accounts WHERE id=?", (acc_id,)).fetchone()
            if not acc_row:
                raise RuntimeError("账户不存在")
            acc = dict(acc_row)
            sess = connectors.open_session(acc, resolve_secret(acc), retry=True)
            sess.select_inbox()
            uids = [uid for _mid, uid in items]
            if action == "delete":
                sess.delete(uids)
            else:
                sess.mark_read(uids, action == "read")
            succeeded.extend(mid for mid, _uid in items)
        except Exception as exc:
            errors.append(f"账户{acc_id}: {str(exc)[:100]}")
        finally:
            if sess is not None:
                sess.close()
    return succeeded, errors


def _advance_watermark(last_uid: int, requested: list[int], failed) -> int:
    """计算新的同步水位：只推进到第一个失败 UID 之前。

    水位之后的 UID 下一轮会重新拉取；已入库的邮件靠 UNIQUE(account_id, uid)
    幂等跳过，所以宁可重拉也不能跳过失败的邮件。
    """
    failed = set(failed)
    watermark = last_uid
    for uid in sorted(requested):
        if uid in failed:
            break
        watermark = max(watermark, uid)
    return watermark


# 每块抓取的邮件数：抓完一块就立刻入库，再去抓下一块，避免整轮邮件的正文同时驻留内存
FETCH_CHUNK_UIDS = 10


def _iter_fetched(sess, uids: list[int], failed: set):
    """按 FETCH_CHUNK_UIDS 逐块抓取，边抓边把该块的邮件交给调用方入库。

    生成器没有把当前块交完就不会去抓下一块，所以同一时间只有一块邮件的正文
    在内存里。抓取失败的 UID 累积到 failed，由调用方在结束后统一推进水位。
    """
    for start in range(0, len(uids), FETCH_CHUNK_UIDS):
        msgs, chunk_failed = sess.fetch_messages(uids[start:start + FETCH_CHUNK_UIDS])
        failed.update(chunk_failed)
        yield from msgs


def _unbind_stale_uids(conn, acc_id: int, uidvalidity: int):
    """UIDVALIDITY 变化：旧记录保留在本地，但把 UID 改成负数让出唯一键。

    负 UID 不会与服务器上的任何 UID 冲突，服务器动作也会跳过它们。
    与新的 uidvalidity、归零的水位放在同一个事务里提交，中途失败也不会重复解绑。
    """
    conn.execute("UPDATE messages SET uid=-id WHERE account_id=? AND uid>0", (acc_id,))
    conn.execute("UPDATE accounts SET last_uid=0, uidvalidity=? WHERE id=?", (uidvalidity, acc_id))
    conn.commit()


def _rebind_by_message_id(conn, acc_id: int, message: dict) -> bool:
    """把重建邮箱后的新 UID 绑回同一封信原来的本地记录，保留分类与回收站状态。"""
    msg_id = message.get("msg_id")
    if not msg_id:
        return False
    if conn.execute("SELECT 1 FROM messages WHERE account_id=? AND uid=?",
                    (acc_id, message["uid"])).fetchone():
        return False   # 这个 UID 已经入库，交给后面的 INSERT OR IGNORE 幂等处理
    row = conn.execute(
        "SELECT id FROM messages WHERE account_id=? AND uid<0 AND msg_id=? ORDER BY id LIMIT 1",
        (acc_id, msg_id),
    ).fetchone()
    if not row:
        return False
    conn.execute("UPDATE messages SET uid=? WHERE id=?", (message["uid"], row["id"]))
    return True


# ---------- 已读状态双向同步（可选开关 sync_read_state，默认关闭） ----------

# 拉取方向每轮只看最近这么多封本地未读邮件，避免每轮把整个收件箱的 FLAGS 都取一遍
READ_STATE_PULL_LIMIT = 200


def read_state_sync_enabled() -> bool:
    """「与邮箱服务器同步已读状态」开关是否开启。

    两个方向必须由同一个开关控制：只开拉取时，用户在 MailHub 里标的未读会被
    服务器的 \\Seen 冲回已读。
    """
    return settings_schema.get_bool("sync_read_state")


def _has_seen(marks) -> bool:
    """标记集合里是否有 \\Seen（兼容 bytes 与大小写差异）。"""
    for mark in marks or ():
        text = mark.decode(errors="replace") if isinstance(mark, bytes) else str(mark)
        if text.strip().lower() == "\\seen":
            return True
    return False


def _push_read_state(sess, conn, acc_id: int):
    """把本地登记的已读/未读改动写回服务器，成功的邮件只清掉刚推送的那个待推送值。

    只处理 uid > 0 的行：UIDVALIDITY 变化后解绑的旧记录在服务器上已经没有 UID。
    失败保留 flag_push，下一轮同步再试。
    """
    rows = conn.execute(
        """SELECT id, uid, flag_push FROM messages
           WHERE account_id=? AND flag_push != 0 AND uid > 0 ORDER BY uid""",
        (acc_id,),
    ).fetchall()
    if not rows:
        return
    groups: dict[int, list[tuple[int, int]]] = {}
    for r in rows:
        groups.setdefault(1 if int(r["flag_push"]) > 0 else -1, []).append(
            (int(r["id"]), int(r["uid"])))
    for flag_push in sorted(groups):
        items = groups[flag_push]
        try:
            sess.mark_read([uid for _mid, uid in items], flag_push > 0)
        except Exception as exc:
            # 尽力而为：只记日志（不含凭据），标记保留到下一轮重试
            print(f"[MailHub] 账户{acc_id} 推送已读状态失败：{str(exc)[:120]}", flush=True)
            continue
        # 只清除刚推送的那个值：推送期间用户若又把同一封邮件改成相反的意图
        # （flag_push 从 1 变成 -1），那次新改动必须留着，下一轮再按新意图推送。
        conn.executemany("UPDATE messages SET flag_push=0 WHERE id=? AND flag_push=?",
                         [(mid, flag_push) for mid, _uid in items])
        conn.commit()


def _pull_read_state(sess, conn, acc_id: int):
    """把服务器上已读的邮件同步为本地已读。

    只做「服务器已读 → 本地已读」这一个方向：本地未读的邮件才会有变化，
    flag_push != 0 的邮件不在候选里，写回时再用 unread=1 AND flag_push=0 复核一次，
    所以查询与写回之间用户刚标的未读也不会被冲回已读。
    """
    rows = conn.execute(
        """SELECT id, uid FROM messages
           WHERE account_id=? AND unread=1 AND flag_push=0 AND deleted_ts=0 AND uid > 0
           ORDER BY uid DESC LIMIT ?""",
        (acc_id, READ_STATE_PULL_LIMIT),
    ).fetchall()
    if not rows:
        return
    by_uid = {int(r["uid"]): int(r["id"]) for r in rows}
    server_flags = sess.fetch_flags(sorted(by_uid)) or {}
    seen_ids = [by_uid[int(uid)] for uid, marks in server_flags.items()
                if int(uid) in by_uid and _has_seen(marks)]
    if not seen_ids:
        return
    # 写回时再校验一次「仍是未读且没有新的本地改动」：查询与写回之间用户可能刚
    # 把这封邮件标成未读（unread=1、flag_push=-1），不能被服务器的 \Seen 冲回已读。
    conn.executemany(
        "UPDATE messages SET unread=0 WHERE id=? AND unread=1 AND flag_push=0",
        [(mid,) for mid in seen_ids])
    conn.commit()


def _sync_read_state(sess, conn, acc_id: int):
    """已读状态双向同步：先推送本地改动，再拉取服务器标记。

    两个方向都是尽力而为：任何异常只记日志（不含凭据），不影响本轮新邮件的同步，
    也不把账户状态置为 error。
    """
    try:
        _push_read_state(sess, conn, acc_id)
    except Exception as exc:
        print(f"[MailHub] 账户{acc_id} 推送已读状态异常：{str(exc)[:120]}", flush=True)
    try:
        _pull_read_state(sess, conn, acc_id)
    except Exception as exc:
        print(f"[MailHub] 账户{acc_id} 拉取已读状态异常：{str(exc)[:120]}", flush=True)


def sync_account(acc_id: int) -> int:
    """同步单个账户，返回新邮件数；线程内调用"""
    lock = _sync_locks.setdefault(acc_id, threading.Lock())
    if not lock.acquire(blocking=False):
        # 覆盖「检查后、spawn 前锁刚被占用」的竞态：把手动请求放回队列，下次心跳重试
        with _force_lock:
            _force_queue.add(acc_id)
        return 0
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM accounts WHERE id=? AND enabled=1", (acc_id,)).fetchone()
        if not row:
            return 0
        acc = dict(row)
        _set_status(acc_id, "syncing", "连接中")
        secret = resolve_secret(acc)
        sess = connectors.open_session(acc, secret, retry=True)
        try:
            uidvalidity = sess.select_inbox()
            last_uid = acc["last_uid"]
            uid_rebuilt = False
            if uidvalidity and acc["uidvalidity"] and uidvalidity != acc["uidvalidity"]:
                # UIDVALIDITY 变化说明服务器重建了邮箱，旧 UID 全部作废
                _unbind_stale_uids(conn, acc_id, uidvalidity)
                last_uid = 0
                uid_rebuilt = True
            # 已读状态双向同步放在搜索新邮件之前：推送 + 拉取都是尽力而为，
            # 失败只记日志，不影响本轮新邮件入库。UIDVALIDITY 刚变化的那一轮跳过，
            # 因为旧 UID 已经作废，按旧 UID 读写只会误改服务器上的其他邮件。
            if not uid_rebuilt and read_state_sync_enabled():
                _sync_read_state(sess, conn, acc_id)
            uids = sess.search_uids(last_uid)
            new_count = 0
            fresh: list[dict] = []   # 本轮新入库的邮件，用于推送通知
            if uids:
                _set_status(acc_id, "syncing", f"拉取 {len(uids)} 封")
                custom = rules.load_custom_rules(conn)
                # 历史库可能存着会造成灾难性回溯的正则；同步线程不能为此卡死。
                custom = [r for r in custom if rules.is_safe_pattern(r["pattern"])]
                # 分块抓取、分块入库：失败的 UID 与入库错误跨块累计，最后统一推进水位
                failed: set[int] = set()
                insert_error = ""
                for m in _iter_fetched(sess, uids, failed):
                    # —— UIDVALIDITY 变化后，同一封信按 Message-ID 认回原来的本地记录 ——
                    if _rebind_by_message_id(conn, acc_id, m):
                        continue
                    # —— 去重：同一封信可能经转发从多个账户到达，用 Message-ID 二次判重 ——
                    if m.get("msg_id") and _is_duplicate(conn, acc_id, m["msg_id"]):
                        continue

                    # —— 安全扫描：静态分析，绝不访问其中的链接或附件 ——
                    scan = security_scan.scan(
                        m["subject"], m["body_text"], m["sender_name"], m["sender_addr"],
                        reply_to=m.get("reply_to", ""), attachments=m.get("attach_names") or [],
                        html=m.get("body_html", ""), auth_results=m.get("auth_results", ""))

                    signals = m.get("header_signals") or {}
                    ruled = rules.classify_detailed(
                        m["subject"], m["body_text"], m["sender_addr"], bool(m["unsubscribe"]),
                        custom, signals)
                    cat, otp, confidence = ruled["category"], ruled["otp"], ruled["confidence"]
                    # 中/高风险立即保守标记「可疑」；后续三省六部流水线会补齐证据与审计。
                    # 这里只打本地标签，不访问链接、附件，也不执行移动或删除。
                    if security_scan.risk_at_least(scan["risk"], security_scan.RISK_MEDIUM):
                        cat, otp, confidence = "可疑", "", 1.0

                    try:
                        cur = conn.execute(
                            """INSERT OR IGNORE INTO messages
                               (account_id, uid, msg_id, subject, sender_name, sender_addr, to_addr,
                                date_ts, snippet, body_text, body_html, category, otp_code, unread,
                                has_attach, unsubscribe, unsubscribe_kind, unsubscribe_target,
                                created_ts, risk_level, risk_reasons, needs_review, confidence,
                                header_signals, template_key, body_truncated)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (acc_id, m["uid"], m["msg_id"], m["subject"], m["sender_name"],
                             m["sender_addr"], m.get("to_addr", ""), m["date_ts"], m["snippet"],
                             m["body_text"], m["body_html"], cat, otp, m["unread"], m["has_attach"],
                             m["unsubscribe"], m.get("unsubscribe_kind", ""),
                             m.get("unsubscribe_target", ""), time.time(), scan["risk"],
                             " · ".join(scan["reasons"])[:500], 0, confidence,
                             json.dumps(signals, sort_keys=True),
                             billing.template_key(m["sender_addr"], m["subject"]),
                             m.get("body_truncated", 0)),
                        )
                        if cur.rowcount:
                            new_count += 1
                            # 验证码在这里立即推送（规则提取，保证时效）；重要/安全邮件
                            # 等治理裁决后再推送，避免按规则初判误推
                            if otp:
                                fresh.append({"subject": m["subject"],
                                              "sender_addr": m["sender_addr"],
                                              "category": cat, "otp_code": otp, "importance": 0,
                                              "risk": scan["risk"]})
                    except Exception as exc:
                        # 入库失败不能被水位跳过，记为失败，下次同步重试
                        failed.add(m["uid"])
                        insert_error = insert_error or str(exc)[:120]
                last_error = ""
                if failed:
                    last_error = f"{len(failed)} 封邮件拉取或入库失败，下次同步重试"
                    if insert_error:
                        last_error += f"（{insert_error}）"
                conn.execute(
                    "UPDATE accounts SET last_uid=?, uidvalidity=?, last_sync=?, last_error=? WHERE id=?",
                    (_advance_watermark(last_uid, uids, failed), uidvalidity, time.time(),
                     last_error[:200], acc_id),
                )
            else:
                conn.execute(
                    "UPDATE accounts SET uidvalidity=?, last_sync=?, last_error='' WHERE id=?",
                    (uidvalidity, time.time(), acc_id),
                )
            conn.commit()
            _record_sync_success(acc_id)
            if _account_exists(conn, acc_id):
                _set_status(acc_id, "idle", "", new_count)
            else:
                # 账户已在同步期间被删除：不要把它写回状态表
                with _status_lock:
                    STATUS.pop(acc_id, None)
            if fresh:
                notify.notify_new_messages(fresh, acc["name"])
            return new_count
        finally:
            sess.close()
    except Exception as e:
        # 状态里的说明只给用户看中文；原始异常只记类型，异常文本里可能带凭据，也会暴露服务器平台
        print(f"[MailHub] 账户{acc_id} 同步失败：{type(e).__name__}", flush=True)
        err = mail_client.connection_error_text(e)[:200]
        try:
            conn.execute("UPDATE accounts SET last_error=?, last_sync=? WHERE id=?",
                         (err, time.time(), acc_id))
            conn.commit()
        except Exception:
            pass
        if _account_exists(conn, acc_id):
            _record_sync_failure(acc_id)
            _set_status(acc_id, "error", err)
        else:
            with _status_lock:
                STATUS.pop(acc_id, None)
                _FAIL_BACKOFF.pop(acc_id, None)
        return 0
    finally:
        lock.release()



def trim_old_bodies():
    """正文瘦身：超过保留天数的邮件清空 body（保留头信息/摘要/验证码），防 SQLite 无限膨胀"""
    days = settings_schema.get_int("body_keep_days")
    if days <= 0:
        return
    cutoff = time.time() - days * 86400
    conn = get_conn()
    cur = conn.execute(
        "UPDATE messages SET body_text='', body_html='' "
        "WHERE date_ts < ? AND (body_text != '' OR body_html != '')",
        (cutoff,),
    )
    conn.commit()
    if cur.rowcount > 500:
        # 大批量瘦身后回收磁盘空间（库不大，秒级完成）
        conn.execute("VACUUM")


def backfill_readable_bodies(batch: int = 200) -> int:
    """一次性：旧邮件的纯文本若只是「在浏览器中查看」占位，改存 HTML 转出的文字，
    让规则、AI 和账单分级都能读到真正的内容。返回修正的邮件数。"""
    if get_setting("body_readable_v1") == "1":
        return 0
    conn = get_conn()
    last_id, fixed = 0, 0
    while True:
        rows = conn.execute(
            "SELECT id, body_text, body_html FROM messages WHERE id > ? AND body_html != '' "
            "ORDER BY id LIMIT ?", (last_id, batch)).fetchall()
        if not rows:
            break
        for r in rows:
            last_id = r["id"]
            text = mail_client.readable_body(r["body_text"], r["body_html"])
            if text == r["body_text"]:
                continue
            text = mail_client.tidy_body(text)
            conn.execute("UPDATE messages SET body_text=?, snippet=? WHERE id=?",
                         (text, mail_client.make_snippet(text), r["id"]))
            fixed += 1
        conn.commit()
    set_setting("body_readable_v1", "1")
    return fixed


def push_alerts(alerts) -> None:
    """推送治理裁决后的重要/安全新邮件；按账户分组，失败不影响治理结果。"""
    by_account: dict[str, list[dict]] = {}
    for item in alerts or []:
        by_account.setdefault(str(item.get("account_name") or ""), []).append(item)
    for account_name, items in by_account.items():
        try:
            notify.notify_new_messages(items, account_name)
        except Exception:
            traceback.print_exc()


def ai_classify_pending(limit: int = 30):
    """兼容旧调用名：执行完整自动三省六部治理，而不是创建人工复核队列。"""
    result = governance.run_governance(limit=limit, trigger="sync")
    push_alerts(result.pop("alerts", None))
    return result


def generate_digest(force: bool = False) -> str:
    """生成今日晨报（过去 24h 邮件）；force=True 覆盖已有"""
    conn = get_conn()
    day = datetime.now(TZ).strftime("%Y-%m-%d")
    if not force:
        row = conn.execute("SELECT content FROM digests WHERE day=?", (day,)).fetchone()
        if row:
            return row["content"]
    since = time.time() - 86400
    rows = conn.execute(
        """SELECT subject, sender_addr, category, bill_tier FROM messages
           WHERE date_ts > ? AND deleted_ts=0 ORDER BY date_ts DESC LIMIT 120""",
        (since,),
    ).fetchall()
    mails = [{"subject": r["subject"], "sender": r["sender_addr"],
              "category": governance.display_category(r["category"], r["bill_tier"])}
             for r in rows]
    content = ai.make_digest(mails)
    conn.execute(
        "INSERT INTO digests(day, content, created_ts) VALUES(?,?,?) "
        "ON CONFLICT(day) DO UPDATE SET content=excluded.content, created_ts=excluded.created_ts",
        (day, content, time.time()),
    )
    conn.commit()
    return content


def auto_clean():
    """定时清理过期验证码邮件和一般账单（各自独立开关，默认关闭）。

    这是唯一的无人值守破坏性动作，因此约束最严：
      - 只处理「验证码」和「一般账单」，且逐封过 message_ops.gate 策略闸门
      - 默认软删除进回收站，可撤销
      - 只有用户显式开启 clean_server 才连服务器一起删（视为用户已建立规则）
      - 全程写审计日志
    """
    otp_days = settings_schema.get_int("clean_otp_days")
    bill_days = settings_schema.get_int("clean_bill_minor_days")
    server_too = settings_schema.get_bool("clean_server")
    conn = get_conn()
    now_ts = time.time()
    rows = []
    if otp_days > 0:
        rows += conn.execute(
            """SELECT id, account_id, uid, category, bill_tier, has_attach, importance, sender_addr
               FROM messages WHERE category='验证码' AND date_ts < ? AND deleted_ts=0""",
            (now_ts - otp_days * 86400,),
        ).fetchall()
    if bill_days > 0:
        # 一般账单（收入到账、零金额、例行流水等）；带附件或重要度高的仍由策略保护
        rows += conn.execute(
            """SELECT id, account_id, uid, category, bill_tier, has_attach, importance, sender_addr
               FROM messages WHERE category='账单' AND bill_tier=? AND date_ts < ? AND deleted_ts=0""",
            (billing.TIER_MINOR, now_ts - bill_days * 86400),
        ).fetchall()
    if not rows:
        return

    action = "purge" if server_too else "soft_delete"
    # user_rule=True：用户在设置里显式启用了这条清理策略，等价于建立了规则。
    # 这是无人值守的系统任务，受保护邮件（附件/重要/账单/安全）一律不动。
    targets, blocked_items = message_ops.gate(
        action, [dict(r) for r in rows], actor="system", user_rule=True, confirmed=server_too)
    # 审计里只用到拦截原因：数量（len）和第一条原因，与逐封过策略时相同
    blocked = [b["reason"] for b in blocked_items]

    if not targets:
        if blocked:
            audit(action, actor="system", target_ids=[], allowed=False,
                  reason=f"自动清理全部被拦截：{blocked[0]}")
        return

    ids = [m["id"] for m in targets]
    errors: list[str] = []
    if server_too:
        # 只有服务器确认删除成功的邮件才移除本地记录；失败的留待下次重试
        confirmed_ids, errors = apply_server_action(ids, "delete")
        ids, undo = message_ops.finish_removal(
            conn, "purge", ids, server_confirmed=confirmed_ids)
    else:
        ids, undo = message_ops.finish_removal(conn, "soft_delete", ids, ts=time.time())
    conn.commit()
    scopes = []
    if otp_days > 0:
        scopes.append(f"{otp_days} 天前的验证码邮件")
    if bill_days > 0:
        scopes.append(f"{bill_days} 天前的一般账单")
    reason = f"自动清理{'和'.join(scopes)}，{len(blocked)} 封被策略保护"
    if errors:
        reason += f"；服务器删除失败 {len(errors)} 项：{errors[0]}"
    # 必须显式 allowed=True：服务器全部失败时 ids 为空，这条审计仍然是放行记录
    message_ops.record_action(action, actor="system", ids=ids, reason=reason,
                              undo_payload=undo, allowed=True)


class SyncEngine:
    """轻量调度器：30s 心跳，按账户 poll_interval 触发同步；每天定时晨报与清理"""

    def __init__(self):
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._workers = 0
        self._workers_lock = threading.Lock()
        self._gov_thread = None        # 当前治理线程：同一时间只允许一个
        self._last_daily = ""          # 上一次执行每日任务的日期键

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="sync-loop").start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def trigger(self, acc_id: int, *, clear_backoff: bool = True) -> bool:
        acc_id = int(acc_id)
        if clear_backoff:
            # 手动触发同步立即清除连续失败退避，保证用户随时可重试
            _record_sync_success(acc_id)
        elif _in_backoff(acc_id):
            # 实验性 IDLE 等自动唤醒必须尊重连续失败退避期，不绕过退避
            return False
        with _force_lock:
            _force_queue.add(acc_id)
        self._wake.set()
        return True

    def trigger_all(self):
        conn = get_conn()
        rows = conn.execute("SELECT id FROM accounts WHERE enabled=1").fetchall()
        with _force_lock:
            for r in rows:
                _record_sync_success(r["id"])
                _force_queue.add(r["id"])
        self._wake.set()

    def _drain_force_queue(self) -> list[int]:
        with _force_lock:
            pending = sorted(_force_queue)
            _force_queue.clear()

        skipped: list[int] = []
        requeued: list[int] = []
        for i, acc_id in enumerate(pending):
            if _is_syncing(acc_id):
                # 正在同步：本轮不 spawn，留在队列里等下一次心跳
                skipped.append(acc_id)
                continue
            if not self._spawn(acc_id):
                requeued = skipped + pending[i:]
                break
        else:
            requeued = skipped
        if requeued:
            with _force_lock:
                _force_queue.update(requeued)
        return requeued

    def _spawn(self, acc_id: int):
        with self._workers_lock:
            if self._workers >= 3:  # 小内存机器，限制并发
                return False
            self._workers += 1

        def run():
            try:
                n = sync_account(acc_id)
                if n:
                    try:
                        ai_classify_pending(max(30, n))
                    except Exception:
                        pass
            finally:
                with self._workers_lock:
                    self._workers -= 1

        threading.Thread(target=run, daemon=True).start()
        return True

    def _loop(self):
        if self._stop.wait(5):  # 等应用完全启动
            return
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self._tick()
            except Exception:
                traceback.print_exc()
            self._wake.wait(30)

    def _tick(self):
        """单次心跳：排空手动队列 → 按 poll_interval 调度 → 异步治理 → 每日任务。"""
        conn = get_conn()
        now = time.time()
        # 手动触发优先
        self._drain_force_queue()
        for r in conn.execute(
            "SELECT id, poll_interval, last_sync FROM accounts WHERE enabled=1"
        ).fetchall():
            if _is_syncing(r["id"]) or _in_backoff(r["id"], now):
                continue   # 同步进行中或处于连续失败退避期，本轮跳过
            if now - (r["last_sync"] or 0) >= max(60, r["poll_interval"] or 300):
                self._spawn(r["id"])
        # 治理会调用 AI，可能跑几分钟：放到独立守护线程，且同一时间只允许一个。
        # governance.run_governance 自带 _RUN_LOCK，忙时返回 busy，这里不用再加锁。
        gov = self._gov_thread
        if gov is None or not gov.is_alive():
            try:
                pending = governance.governance_status()["pending"]
            except Exception:
                traceback.print_exc()
                pending = False
            if pending:
                self._gov_thread = threading.Thread(
                    target=self._governance_worker, daemon=True, name="sync-governance")
                self._gov_thread.start()
        # 每日任务：晨报 + 清理（本地时区到点后执行一次）
        local = datetime.now(TZ)
        digest_hour = settings_schema.get_int("digest_hour")
        day_key = local.strftime("%Y-%m-%d")
        if local.hour >= digest_hour and self._last_daily != day_key:
            self._last_daily = day_key
            if ai.ai_config()["enabled"]:
                try:
                    generate_digest()
                except Exception:
                    traceback.print_exc()
            try:
                auto_clean()
            except Exception:
                traceback.print_exc()
            try:
                trim_old_bodies()
            except Exception:
                traceback.print_exc()

    def _governance_worker(self):
        """治理线程体：异常只打印，绝不从线程里抛出去。"""
        try:
            ai_classify_pending(120)
        except Exception:
            traceback.print_exc()


engine = SyncEngine()
