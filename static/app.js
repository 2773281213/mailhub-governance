/* MailHub 前端逻辑：hash 路由单页应用（零外部依赖原生图表、防钓鱼展示、人工纠偏与规则模拟器） */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

let META = null;
let inboxState = {
  category: "", account: 0, unread: -1, hasAttach: -1, risk: "", attention: 0, q: "",
  page: 1, selected: new Set(), allMatching: false, total: 0, pageIds: [], focusIdx: -1,
};
let auditState = { offset: 0, limit: 30, action: "", allowed: -1 };
let ruleEditId = 0;
let otpTimer = null, statusTimer = null, syncPollTimer = null;
let settingsDirty = false, activeView = "", lastRouteHash = "", suppressNextHash = false;
let lastModalOpener = null, lastDrawerOpener = null;
const accountTestErrors = new Map();

/* ---------- 主题与基础设施 ---------- */

const THEME_KEY = "mailhub.theme";
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const icoEl = $("#theme-ico"), lblEl = $("#theme-lbl");
  if (icoEl) icoEl.textContent = theme === "dark" ? "☀" : "☾";
  if (lblEl) lblEl.textContent = theme === "dark" ? "浅色" : "深色";
  const metaTheme = $('meta[name="theme-color"]');
  if (metaTheme) metaTheme.setAttribute("content", theme === "dark" ? "#0e1218" : "#eef3f9");
}
function initTheme() {
  let saved = "";
  try { saved = localStorage.getItem(THEME_KEY) || ""; } catch (e) {}
  const prefersDark = window.matchMedia?.("(prefers-color-scheme: dark)").matches;
  applyTheme(saved === "dark" || saved === "light" ? saved : (prefersDark ? "dark" : "light"));
}
function toggleTheme() {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  try { localStorage.setItem(THEME_KEY, next); } catch (e) {}
  applyTheme(next);
}

async function api(path, opts = {}) {
  const res = await fetch("/api" + path, {
    headers: { "Content-Type": "application/json" },
    credentials: "same-origin",
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) {
    if (path !== "/login") showLogin();
    const err = new Error(data.detail || (path === "/login" ? "密码错误" : "未登录"));
    err.status = 401;
    throw err;
  }
  if (!res.ok) {
    const detail = data.detail;
    const detailText = detail && typeof detail === "object"
      ? (typeof detail.message === "string" ? detail.message : `请求失败 (${res.status})`)
      : (detail || `请求失败 (${res.status})`);
    const err = new Error(detailText);
    err.status = res.status;
    err.code = detail && typeof detail === "object" ? String(detail.code || "") : "";
    err.retryAfter = Number.parseInt(res.headers.get("Retry-After") || "0", 10) || 0;
    err.protected = res.headers.get("X-MailHub-Protected") === "1";
    throw err;
  }
  return data;
}

document.addEventListener("click", ev => {
  if (ev.target instanceof HTMLInputElement && ev.target.classList.contains("select-on-click")) {
    ev.target.select();
  }
});

function toast(msg, isErr = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (isErr ? " err" : "");
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.add("hidden"), 2800);
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000), now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  const pad = n => String(n).padStart(2, "0");
  if (sameDay) return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (d.getFullYear() === now.getFullYear()) return `${d.getMonth() + 1}/${d.getDate()}`;
  return `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()}`;
}

function fmtDateTime(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString("zh-CN");
}

function ago(ts) {
  if (!ts) return "从未";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return `${s | 0} 秒前`;
  if (s < 3600) return `${(s / 60) | 0} 分钟前`;
  if (s < 86400) return `${(s / 3600) | 0} 小时前`;
  return `${(s / 86400) | 0} 天前`;
}

function copyText(text) {
  (navigator.clipboard?.writeText(text) || Promise.reject()).then(
    () => toast(`已复制: ${text}`),
    () => {
      const ta = document.createElement("textarea");
      ta.value = text; document.body.appendChild(ta); ta.select();
      document.execCommand("copy"); ta.remove(); toast(`已复制: ${text}`);
    });
}

/* 下载受鉴权保护的导出文件：fetch 带上 Cookie 与同源 CSRF 头，再转成 Blob 下载。 */
async function downloadFile(path, opts = {}, fallbackName = "download") {
  const res = await fetch(path, { credentials: "same-origin", ...opts });
  if (res.status === 401) { showLogin(); throw new Error("未登录"); }
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    throw new Error(data.detail || `下载失败 (${res.status})`);
  }
  const blob = await res.blob();
  const cd = res.headers.get("Content-Disposition") || "";
  const m = /filename="?([^";]+)"?/i.exec(cd);
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = m ? m[1] : fallbackName;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 30000);
  return blob.size;
}

/* 防钓鱼发件人展示（与 Android 端 SECURITY.md 第八节一致）：
   风险邮件或显示名内嵌其他邮箱地址时，主行强制展示真实发件地址，避免伪造显示名误导。 */
const ADDR_IN_NAME_RE = /[\w.+-]+@([\w-]+\.[\w.-]+)/;
function isRiskyMessage(m) {
  return m?.category === "可疑" || m?.risk_level === "high" || m?.risk_level === "medium";
}
function isSpoofedSenderName(m) {
  const name = String(m?.sender_name || "");
  const addr = String(m?.sender_addr || "").toLowerCase();
  const hit = ADDR_IN_NAME_RE.exec(name);
  if (!hit) return false;
  const realDom = addr.split("@")[1] || "";
  return !!realDom && hit[1].toLowerCase() !== realDom;
}
function safeSenderDisplay(m) {
  const spoofed = isSpoofedSenderName(m);
  const risky = isRiskyMessage(m);
  if (risky || spoofed) {
    return {
      text: m.sender_addr || m.sender_name || "(未知发件人)",
      warn: true,
      title: spoofed
        ? `显示名「${m.sender_name}」与真实发件地址 ${m.sender_addr} 不符`
        : `真实发件人：${m.sender_addr}`,
    };
  }
  return {
    text: m.sender_name || m.sender_addr || "(未知发件人)",
    warn: false,
    title: m.sender_addr || "",
  };
}
function dedupeSnippet(subject, summary, snippet) {
  const s = (summary || snippet || "").trim();
  const sub = (subject || "").trim();
  if (!s || s === sub || (sub.length >= 4 && s.startsWith(sub) && s.length <= sub.length + 2)) return "";
  return s;
}

const MINISTRY_ORDER = ["吏部", "户部", "礼部", "兵部", "刑部", "工部"];
const SOURCE_LABELS = {
  rules: "本地规则", rule: "本地规则", ai: "AI 语义判定", ai_risk: "AI 风险识别",
  security: "刑部安全扫描", fallback: "规则兜底回退", ai_disabled: "本地保守规则",
  user: "人工修正",
};
const EVIDENCE_LABELS = {
  bulk: "群发特征", attachment: "含附件", unsubscribe: "含退订头", otp: "含验证码",
  financial: "财务信号", security: "安全信号", subscription: "订阅信号",
  important_relationship: "重要往来", prompt_injection: "疑似提示注入", ai_consulted: "已交 AI 评估",
};
const ACTION_LABELS = {
  soft_delete: "移入回收站", purge: "永久删除", read: "标为已读", unread: "标为未读",
  restore: "回收站恢复", undo: "撤销操作", governance_run: "三省六部分拣",
  change_category: "修正分类", batch_category: "批量改分类", apply_rules: "应用自定义规则",
  bill_tier: "账单定级", delete_account: "删除账户", change_password: "修改管理密码",
  revoke_session: "吊销设备会话", revoke_sessions: "退出其他设备", clean: "批量清理",
  backup_database: "下载数据库备份", export_audit: "导出审计日志", unsubscribe: "一键退订",
};
const ACTOR_LABELS = { user: "管理员", system: "系统", ai: "AI", rule: "规则", demo: "演示" };
const FIELD_LABELS = { sender: "发件人", subject: "主题", body: "正文" };

/* ---------- 三省六部卡片（仪表盘完整版 + 收件箱紧凑版） ---------- */

function governanceCardHtml(status) {
  const last = status?.last_run;
  const counts = last?.ministry_counts || {};
  const finished = last?.finished_ts || last?.started_ts || 0;
  const state = status?.running ? "自动裁决进行中"
    : last?.status === "failed" ? "上次运行失败"
    : last ? `上次完成于 ${ago(finished)}` : "尚未运行";
  return `
    <div class="card governance-card">
      <div class="governance-main">
        <div class="governance-title">
          <span class="governance-seal">三省</span>
          <div><h3>${ico("sparkle")} 三省六部自动分拣</h3>
            <p>中书提案 · 门下自动安全裁决 · 尚书落地标签；无需逐封确认，不执行删除、转发或回复。</p>
          </div>
        </div>
        <button class="btn primary" data-governance-run ${status?.running ? "disabled" : ""}>
          ${status?.running ? "分拣进行中…" : "一键自动分拣"}
        </button>
      </div>
      <div class="governance-stats">
        <span><b>${status?.pending || 0}</b> 待治理</span>
        <span><b>${last?.processed_count || 0}</b> 上次处理</span>
        <span><b>${last?.fallback_count || 0}</b> 自动回退</span>
        <span><b>${last?.suspicious_count || 0}</b> 标记可疑</span>
        <span class="governance-state">${esc(state)} <a href="#/safety?tab=runs">治理轨迹 →</a></span>
      </div>
      <div class="ministry-strip">
        ${MINISTRY_ORDER.map(m => `<span><b>${m}</b> ${counts[m] || 0}</span>`).join("")}
      </div>
      ${last?.status === "failed" && last?.error ? `<div class="governance-error">${esc(last.error)}</div>` : ""}
    </div>`;
}

function governanceCompactHtml(status) {
  const last = status?.last_run;
  const finished = last?.finished_ts || last?.started_ts || 0;
  const state = status?.running ? "分拣进行中…"
    : last ? `上次 ${ago(finished)}（处理 ${last.processed_count || 0} 封）` : "尚未运行";
  return `
    <div class="gov-bar">
      <span class="gov-bar-seal">三省六部</span>
      <span>待治理 <b>${status?.pending || 0}</b></span>
      <span>可疑 <b>${last?.suspicious_count || 0}</b></span>
      <span class="faint">${esc(state)}</span>
      <div class="spacer"></div>
      <a href="#/safety?tab=runs" class="link-btn">运行轨迹</a>
      <button class="btn sm primary" data-governance-run ${status?.running ? "disabled" : ""}>
        ${status?.running ? "分拣中…" : "一键分拣"}
      </button>
    </div>`;
}

const RESORT_DAYS = 7;
function governanceSummary(run) {
  const parts = [`处理 ${run.processed_count || 0} 封`];
  if (run.ai_count) parts.push(`AI 判定 ${run.ai_count} 封`);
  if (run.fallback_count) parts.push(`规则兜底 ${run.fallback_count} 封`);
  return parts.join("，");
}
async function runGovernanceFlow() {
  let run = (await api("/governance/run", { method: "POST" })).last_run || {};
  if ((run.selected_count || 0) > 0) {
    toast(`自动分拣完成：${governanceSummary(run)}`);
    return true;
  }
  if (!confirm(`没有待分拣的邮件：新邮件在同步时已经自动分拣过了。\n\n要按当前的规则和 AI 重新分拣最近 ${RESORT_DAYS} 天的邮件吗？（会调用 AI 接口，邮件较多时需要一些时间）`)) {
    toast("没有待分拣的邮件");
    return false;
  }
  toast(`正在重新分拣最近 ${RESORT_DAYS} 天的邮件…`);
  run = (await api("/governance/run", { method: "POST", body: { days: RESORT_DAYS } })).last_run || {};
  toast(`重新分拣完成：${governanceSummary(run)}`);
  return true;
}

function bindGovernanceRun(root, refresh) {
  const button = $("[data-governance-run]", root);
  if (!button) return;
  button.addEventListener("click", async () => {
    const orig = button.textContent;
    button.disabled = true;
    button.textContent = "三省会审中…";
    try {
      await runGovernanceFlow();
      await refresh();
      refreshBadge();
    } catch (e) {
      toast(e.message, true);
      button.disabled = false;
      button.textContent = orig;
    }
  });
}

/* ---------- 图标与极简 Markdown ---------- */

const ICONS = {
  sparkle: `<path d="M12 3.2 13.6 8 18.4 9.6 13.6 11.2 12 16 10.4 11.2 5.6 9.6 10.4 8Z"/><path d="M18.5 15.5 19.2 17.6 21.3 18.3 19.2 19 18.5 21.1 17.8 19 15.7 18.3 17.8 17.6Z"/>`,
  plug: `<path d="M9 3v5"/><path d="M15 3v5"/><path d="M6.5 8h11v3.2a5.5 5.5 0 0 1-11 0Z"/><path d="M12 16.7V21"/>`,
  bell: `<path d="M18 9a6 6 0 1 0-12 0c0 5-2 6.5-2 6.5h16S18 14 18 9Z"/><path d="M13.7 19a2 2 0 0 1-3.4 0"/>`,
  broom: `<path d="M15.5 3.5 20 8"/><path d="M9.5 12 12 9.5l2.5 2.5"/><path d="m4 20 4.2-1.4a3 3 0 0 0 1.9-1.9L11.5 12l4 4-4.8 1.4a3 3 0 0 0-1.9 1.9Z"/>`,
  key: `<circle cx="8" cy="12" r="4.2"/><path d="M12.2 12H21"/><path d="M17.5 12v3.4"/><path d="M20.4 12v2.4"/>`,
  shield: `<path d="M12 3 5 6v5.4c0 4.4 3 8.2 7 9.6 4-1.4 7-5.2 7-9.6V6Z"/>`,
  ruler: `<path d="m4.5 15.5 11-11a2 2 0 0 1 2.8 0l1.2 1.2a2 2 0 0 1 0 2.8l-11 11a2 2 0 0 1-2.8 0l-1.2-1.2a2 2 0 0 1 0-2.8Z"/><path d="m9 11 1.6 1.6"/><path d="m12 8 1.6 1.6"/><path d="m6 14 1.6 1.6"/>`,
  chart: `<path d="M4 20V10"/><path d="M10 20V4"/><path d="M16 20v-7"/><path d="M21 20H3"/>`,
  pie: `<path d="M12 3a9 9 0 1 0 9 9h-9Z"/><path d="M15 3.6A9 9 0 0 1 20.4 9H15Z"/>`,
  star: `<path d="m12 4 2.5 5.1 5.6.8-4 3.9 1 5.6-5.1-2.7L6.9 19.4l1-5.6-4-3.9 5.6-.8Z"/>`,
  news: `<path d="M4.5 5.5h12v13h-12z"/><path d="M16.5 9H20v7.5a2 2 0 0 1-4 0Z"/><path d="M7 9h7"/><path d="M7 12.5h7"/><path d="M7 16h4"/>`,
  inbox: `<rect x="2.5" y="4.5" width="19" height="15" rx="3"/><path d="m3.5 7 7.3 5.2a2 2 0 0 0 2.4 0L20.5 7"/>`,
  dot: `<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="3" fill="currentColor" stroke="none"/>`,
};
function ico(name, size = 17) {
  return `<svg class="ico" viewBox="0 0 24 24" width="${size}" height="${size}" fill="none"
    stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${ICONS[name] || ""}</svg>`;
}

function miniMd(src) {
  const lines = esc(src).split("\n");
  let out = "", inList = false;
  for (let line of lines) {
    line = line.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
    const m = line.match(/^\s*[-*]\s+(.*)/);
    if (m) { if (!inList) { out += "<ul>"; inList = true; } out += `<li>${m[1]}</li>`; continue; }
    if (inList) { out += "</ul>"; inList = false; }
    if (/^#{1,4}\s/.test(line)) out += `<p><strong>${line.replace(/^#+\s*/, "")}</strong></p>`;
    else if (line.trim()) out += `<p>${line}</p>`;
  }
  if (inList) out += "</ul>";
  return out;
}

/* ---------- 实时同步状态轮询 ---------- */

function startSyncPolling() {
  clearInterval(syncPollTimer);
  let ticks = 0;
  const pill = $("#sync-live-pill");
  const check = async () => {
    ticks++;
    try {
      const st = await api("/status");
      const entries = Object.values(st || {});
      const syncing = entries.filter(x => x.state === "syncing");
      const errors = entries.filter(x => x.state === "error");
      if (syncing.length) {
        if (pill) {
          pill.textContent = `同步中 (${syncing.length}) · ${syncing[0].msg || "连接中"}`;
          pill.classList.remove("hidden");
        }
        if (!$("#view-accounts").classList.contains("hidden")) renderAccounts();
      } else {
        clearInterval(syncPollTimer); syncPollTimer = null;
        if (pill) pill.classList.add("hidden");
        refreshBadge();
        if (!$("#view-accounts").classList.contains("hidden")) renderAccounts();
        if (errors.length && ticks > 1) toast(`同步结束，${errors.length} 个账户失败`, true);
        else if (ticks > 1) {
          const totalNew = entries.reduce((sum, x) => sum + (x.new || 0), 0);
          if (totalNew > 0) toast(`同步完成，新增 ${totalNew} 封邮件`);
        }
      }
    } catch (e) {
      clearInterval(syncPollTimer); syncPollTimer = null;
      if (pill) pill.classList.add("hidden");
    }
    if (ticks >= 15) {
      clearInterval(syncPollTimer); syncPollTimer = null;
      if (pill) pill.classList.add("hidden");
    }
  };
  check();
  syncPollTimer = setInterval(check, 2000);
}

/* ---------- 登录与全局按钮 ---------- */

function detectBrowserLabel() {
  const ua = navigator.userAgent || "";
  if (/Edg\//.test(ua)) return "Web · Edge";
  if (/Firefox\//.test(ua)) return "Web · Firefox";
  if (/Chrome\//.test(ua)) return "Web · Chrome";
  if (/Safari\//.test(ua)) return "Web · Safari";
  return "Web 浏览器";
}

async function refreshInitialPasswordHint() {
  const el = $("#login-init-hint");
  if (!el) return;
  try {
    const h = await fetch("/api/health", { credentials: "same-origin" }).then(r => r.json());
    if (h?.initial_password_pending) {
      el.innerHTML = '首次启动已自动生成随机管理密码，保存在服务器数据目录下的 <code>initial-admin-password.txt</code>（登录后前往「设置 → 修改管理密码」更改后自动删除）。';
      el.classList.remove("hidden");
    } else {
      el.textContent = "";
      el.classList.add("hidden");
    }
  } catch (e) {
    el.classList.add("hidden");
  }
}

function showLogin() {
  clearInterval(syncPollTimer); syncPollTimer = null;
  clearInterval(otpTimer); otpTimer = null;
  settingsDirty = false;
  $("#app").classList.add("hidden");
  $("#login-view").classList.remove("hidden");
  refreshInitialPasswordHint();
  $("#login-password").focus();
}

async function boot() {
  initTheme();
  try {
    META = await api("/me");
    $("#login-view").classList.add("hidden");
    $("#app").classList.remove("hidden");
    if (!location.hash || location.hash === "#/") location.hash = "#/dashboard";
    route();
    if (!statusTimer) statusTimer = setInterval(refreshBadge, 45000);
    refreshBadge();
  } catch (e) { /* 401 已由 api() 处理 */ }
}

$("#login-form").addEventListener("submit", async ev => {
  ev.preventDefault();
  $("#login-error").textContent = "";
  try {
    await api("/login", {
      method: "POST",
      body: { password: $("#login-password").value, client: "web", device_name: detectBrowserLabel() },
    });
    $("#login-password").value = "";
    boot();
  } catch (e) { $("#login-error").textContent = e.message; }
});

$("#btn-logout").addEventListener("click", async () => {
  await api("/logout", { method: "POST" }).catch(() => {});
  showLogin();
});

$("#btn-sync-all").addEventListener("click", async () => {
  try {
    await api("/sync-all", { method: "POST" });
    toast("已触发全部账户同步");
    startSyncPolling();
  } catch (e) { toast(e.message, true); }
});

$("#btn-theme").addEventListener("click", toggleTheme);
$("#btn-shortcuts").addEventListener("click", openShortcutsModal);

async function refreshBadge() {
  try {
    const d = await api("/messages?unread=1&page_size=10");
    const b = $("#nav-unread");
    if (d.total > 0) { b.textContent = d.total > 99 ? "99+" : d.total; b.classList.remove("hidden"); }
    else b.classList.add("hidden");
  } catch (e) {}
  try {
    const q = await api("/review?limit=200");
    const rb = $("#nav-review");
    if (q.length) { rb.textContent = q.length > 99 ? "99+" : q.length; rb.classList.remove("hidden"); }
    else rb.classList.add("hidden");
  } catch (e) {}
}

/* ---------- 键盘快捷键 ---------- */

function openShortcutsModal() {
  openModal(`
    <h3>键盘快捷键</h3>
    <table class="kbd-table">
      <tr><td><kbd>Esc</kbd></td><td>关闭当前弹窗或邮件详情抽屉</td></tr>
      <tr><td><kbd>/</kbd></td><td>在收件箱快速聚焦搜索框</td></tr>
      <tr><td><kbd>j</kbd> / <kbd>↓</kbd></td><td>收件箱选中下一封邮件</td></tr>
      <tr><td><kbd>k</kbd> / <kbd>↑</kbd></td><td>收件箱选中上一封邮件</td></tr>
      <tr><td><kbd>Enter</kbd></td><td>打开当前聚焦的邮件</td></tr>
      <tr><td><kbd>x</kbd></td><td>勾选/取消当前聚焦的邮件</td></tr>
      <tr><td><kbd>r</kbd></td><td>刷新当前页面</td></tr>
      <tr><td><kbd>?</kbd></td><td>打开本快捷键说明</td></tr>
    </table>
    <div class="ops"><button class="btn primary" id="kbd-close">知道了</button></div>`);
  $("#kbd-close").addEventListener("click", closeModal);
}

function isTypingTarget(el) {
  if (!el) return false;
  const tag = el.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el.isContentEditable;
}

function moveInboxFocus(delta) {
  const rows = $$("#mail-container .mail-row");
  if (!rows.length) return;
  let next = inboxState.focusIdx + delta;
  if (next < 0) next = 0;
  if (next >= rows.length) next = rows.length - 1;
  inboxState.focusIdx = next;
  rows.forEach((r, i) => r.classList.toggle("kbd-focus", i === next));
  rows[next].scrollIntoView({ block: "nearest" });
}

function focusableIn(container) {
  return $$('button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), summary, [tabindex]:not([tabindex="-1"])', container)
    .filter(el => el.offsetParent !== null || el === document.activeElement);
}

function trapDialogFocus(ev, container) {
  const items = focusableIn(container);
  if (!items.length) { ev.preventDefault(); return; }
  const first = items[0], last = items[items.length - 1];
  const inside = container.contains(document.activeElement);
  if (ev.shiftKey) {
    if (!inside || document.activeElement === first) { ev.preventDefault(); last.focus(); }
  } else if (!inside || document.activeElement === last) {
    ev.preventDefault(); first.focus();
  }
}

document.addEventListener("keydown", ev => {
  if (ev.key === "Escape") {
    if (!$("#modal-mask").classList.contains("hidden")) { if (!modalBusy) closeModal(); return; }
    if (!$("#drawer").classList.contains("hidden")) { closeDrawer(); return; }
    return;
  }
  if (ev.key === "Tab") {
    if (!$("#modal-mask").classList.contains("hidden")) { trapDialogFocus(ev, $("#modal")); return; }
    if (!$("#drawer").classList.contains("hidden")) { trapDialogFocus(ev, $("#drawer")); return; }
  }
  if (ev.ctrlKey || ev.metaKey || ev.altKey || isTypingTarget(ev.target)) return;
  if ($("#app").classList.contains("hidden")) return;
  if (!$("#modal-mask").classList.contains("hidden")) return;

  if (ev.key === "?") { ev.preventDefault(); openShortcutsModal(); return; }
  if (ev.key === "/") {
    ev.preventDefault();
    if ($("#view-inbox").classList.contains("hidden")) {
      location.hash = "#/inbox";
      setTimeout(() => $("#f-q")?.focus(), 120);
    } else {
      $("#f-q")?.focus();
    }
    return;
  }
  if (ev.key === "r") { ev.preventDefault(); route(); return; }
  if (!$("#view-inbox").classList.contains("hidden") && $("#drawer").classList.contains("hidden")) {
    if (ev.key === "j" || ev.key === "ArrowDown") { ev.preventDefault(); moveInboxFocus(1); }
    else if (ev.key === "k" || ev.key === "ArrowUp") { ev.preventDefault(); moveInboxFocus(-1); }
    else if (ev.key === "Enter" && inboxState.focusIdx >= 0) {
      const row = $$("#mail-container .mail-row")[inboxState.focusIdx];
      if (row) { ev.preventDefault(); openMail(+row.dataset.id); }
    } else if (ev.key === "x" && inboxState.focusIdx >= 0) {
      const row = $$("#mail-container .mail-row")[inboxState.focusIdx];
      const cb = row?.querySelector(".sel-row");
      if (cb) { ev.preventDefault(); cb.checked = !cb.checked; cb.dispatchEvent(new Event("change")); }
    }
  }
});

/* ---------- 路由 ---------- */

const VIEWS = {
  dashboard: renderDashboard, inbox: renderInbox, otp: renderOtp,
  accounts: renderAccounts, safety: renderSafety, settings: renderSettings,
};

function route() {
  if (suppressNextHash) { suppressNextHash = false; return; }
  const [rawName, queryStr] = (location.hash.replace("#/", "") || "dashboard").split("?");
  const view = VIEWS[rawName] ? rawName : "dashboard";
  if (activeView === "settings" && view !== "settings" && settingsDirty) {
    if (!confirm("设置页有未保存的更改，确认离开并放弃修改？")) {
      suppressNextHash = true;
      location.hash = lastRouteHash || "#/settings";
      return;
    }
    settingsDirty = false;
  }
  if (view === "safety" && queryStr) {
    const tab = new URLSearchParams(queryStr).get("tab");
    if (tab && ["risk", "trash", "audit", "sessions", "runs"].includes(tab)) safetyTab = tab;
  }
  activeView = view;
  lastRouteHash = location.hash || `#/${view}`;
  $$(".sidebar nav a").forEach(a => a.classList.toggle("active", a.dataset.view === view));
  $$(".view").forEach(v => v.classList.add("hidden"));
  $(`#view-${view}`).classList.remove("hidden");
  clearInterval(otpTimer); otpTimer = null;
  VIEWS[view]();
}
window.addEventListener("hashchange", route);
window.addEventListener("beforeunload", ev => {
  if (activeView === "settings" && settingsDirty) {
    ev.preventDefault();
    ev.returnValue = "";
  }
});

/* ---------- 分类色与原生 SVG 图表 ---------- */

const CAT_COLORS = {
  "验证码": "#C77800", "重要": "#D93025", "账单": "#9334E6", "重要账单": "#9334E6",
  "一般账单": "#BB94EE", "安全": "#D01884", "可疑": "#8C1D18", "订阅": "#1E8E3E",
  "通知": "#1A73E8", "其他": "#6C74B8", "未分类": "#9AA0A6",
};
const STACK_ORDER = ["验证码", "通知", "重要", "其他", "订阅", "一般账单", "重要账单", "安全", "可疑"];
const BILL_TIERS = ["重要", "一般"];

function catName(m) {
  return m.category === "账单" && BILL_TIERS.includes(m.bill_tier) ? `${m.bill_tier}账单` : m.category;
}
function catBadge(m) {
  const name = catName(m);
  return `<span class="badge cat-${esc(name)}">${esc(name)}</span>`;
}
function inboxCategories() {
  return (META.categories || []).flatMap(c => (c === "账单" ? BILL_TIERS.map(t => `${t}账单`) : [c]));
}
function categoryQuery(value) {
  const m = /^(重要|一般)账单$/.exec(value || "");
  return m ? { category: "账单", bill_tier: m[1] } : { category: value || "", bill_tier: "" };
}

function jumpToInbox(patch = {}) {
  inboxState = {
    ...inboxState,
    category: "", account: 0, unread: -1, hasAttach: -1, risk: "", attention: 0, q: "", page: 1, focusIdx: -1,
    ...patch,
  };
  if (location.hash === "#/inbox") renderInbox();
  else location.hash = "#/inbox";
}

function renderDailySvgChart(container, days, daily) {
  const activeCats = STACK_ORDER.filter(cat => daily.some(row => (row[cat] || 0) > 0));
  const hiddenCats = new Set();

  const draw = () => {
    const visibleCats = activeCats.filter(c => !hiddenCats.has(c));
    const totals = daily.map(row => visibleCats.reduce((sum, c) => sum + (row[c] || 0), 0));
    const maxVal = Math.max(4, ...totals);
    const step = maxVal <= 5 ? 1 : maxVal <= 20 ? 5 : Math.ceil(maxVal / 4 / 5) * 5;
    const yMax = Math.max(step * 4, Math.ceil(maxVal / step) * step);

    const W = 620, H = 224, padL = 34, padR = 10, padT = 12, padB = 26;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const n = Math.max(1, days.length);
    const colW = plotW / n;
    const barW = Math.min(22, Math.max(8, colW * 0.56));

    const gridLines = [];
    for (let i = 0; i <= 4; i++) {
      const val = Math.round((yMax / 4) * i);
      const y = padT + plotH - (plotH * i) / 4;
      gridLines.push(
        `<line class="svg-grid-line" x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}"/>`
        + `<text class="svg-axis-label" x="${padL - 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="end">${val}</text>`
      );
    }

    const cols = days.map((day, idx) => {
      const cx = padL + colW * idx + colW / 2;
      const x = cx - barW / 2;
      const row = daily[idx] || {};
      let acc = 0;
      const rects = [];
      for (const cat of visibleCats) {
        const v = row[cat] || 0;
        if (!v) continue;
        const h = (v / yMax) * plotH;
        const y = padT + plotH - ((acc + v) / yMax) * plotH;
        acc += v;
        rects.push(`<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(1.5, h - 0.8).toFixed(1)}" rx="2.5" fill="${CAT_COLORS[cat]}"/>`);
      }
      const showLbl = n <= 10 || idx % 2 === 0 || idx === n - 1;
      const lbl = showLbl ? `<text class="svg-axis-label" x="${cx.toFixed(1)}" y="${H - 6}" text-anchor="middle">${esc(day)}</text>` : "";
      return `<g class="svg-bar-col" data-day-idx="${idx}">
        <rect class="bar-bg" x="${(padL + colW * idx).toFixed(1)}" y="${padT}" width="${colW.toFixed(1)}" height="${plotH}" rx="4"/>
        ${rects.join("")}${lbl}
      </g>`;
    }).join("");

    const legend = activeCats.length
      ? `<div class="svg-legend">${activeCats.map(c =>
          `<button type="button" class="svg-legend-item ${hiddenCats.has(c) ? "dim" : ""}" data-legend="${esc(c)}" title="点击隐藏或显示「${esc(c)}」">
            <span class="svg-swatch" style="background:${CAT_COLORS[c]}"></span>${esc(c)}
          </button>`).join("")}</div>`
      : "";

    container.innerHTML = `<div class="svg-chart-wrap">${legend}
      <svg class="daily-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="近 14 天邮件量柱状图">
        ${gridLines.join("")}${cols}
      </svg>
      <div class="svg-tooltip hidden" id="daily-tip"></div>
    </div>`;

    $$("[data-legend]", container).forEach(btn => btn.addEventListener("click", () => {
      const c = btn.dataset.legend;
      if (hiddenCats.has(c)) hiddenCats.delete(c);
      else if (activeCats.length - hiddenCats.size > 1) hiddenCats.add(c);
      draw();
    }));

    const tip = $("#daily-tip", container);
    const wrap = $(".svg-chart-wrap", container);
    $$(".svg-bar-col", container).forEach(g => {
      const idx = +g.dataset.dayIdx;
      g.addEventListener("mouseenter", ev => {
        const row = daily[idx] || {};
        const items = visibleCats.filter(c => row[c] > 0);
        const total = items.reduce((s, c) => s + row[c], 0);
        tip.innerHTML = `<div class="svg-tooltip-title">${esc(days[idx])} · 共 ${total} 封</div>`
          + (items.length ? items.map(c =>
              `<div class="svg-tooltip-row"><span class="lbl"><span class="svg-swatch" style="background:${CAT_COLORS[c]}"></span>${esc(c)}</span><b>${row[c]}</b></div>`).join("")
            : `<div style="color:var(--faint)">当日无邮件</div>`);
        tip.classList.remove("hidden");
        const box = wrap.getBoundingClientRect();
        const left = Math.min(box.width - 170, Math.max(6, ev.clientX - box.left + 12));
        tip.style.left = `${left}px`;
        tip.style.top = "36px";
      });
      g.addEventListener("mouseleave", () => tip.classList.add("hidden"));
    });
  };
  draw();
}

function renderCategoryDonutChart(container, byCategory, onPick) {
  const entries = STACK_ORDER
    .filter(k => (byCategory[k] || 0) > 0)
    .map(k => ({ name: k, value: byCategory[k], color: CAT_COLORS[k] || "#6C74B8" }))
    .sort((a, b) => b.value - a.value);
  const total = entries.reduce((s, x) => s + x.value, 0);
  if (!total) {
    container.innerHTML = `<div class="empty" style="padding:72px 0">还没有邮件数据</div>`;
    return;
  }
  const r = 64, cx = 90, cy = 90, C = 2 * Math.PI * r;
  let offset = 0;
  const slices = entries.map(item => {
    const frac = item.value / total;
    const len = frac * C;
    const gap = entries.length > 1 ? Math.min(2.2, len * 0.25) : 0;
    const dash = `${Math.max(1, len - gap).toFixed(2)} ${(C - Math.max(1, len - gap)).toFixed(2)}`;
    const seg = `<circle class="donut-slice" data-pick="${esc(item.name)}" cx="${cx}" cy="${cy}" r="${r}"
      fill="none" stroke="${item.color}" stroke-width="24"
      stroke-dasharray="${dash}" stroke-dashoffset="${(-offset).toFixed(2)}"><title>${esc(item.name)}：${item.value} 封 (${(frac * 100).toFixed(1)}%)</title></circle>`;
    offset += len;
    return seg;
  }).join("");

  const legendRows = entries.map(item => {
    const pct = ((item.value / total) * 100).toFixed(0);
    return `<button type="button" class="cat-legend-row" data-pick="${esc(item.name)}" title="点击查看「${esc(item.name)}」邮件">
      <span class="svg-swatch" style="background:${item.color}"></span>
      <span class="name">${esc(item.name)}</span>
      <span class="cnt">${item.value}</span>
      <span class="pct">${pct}%</span>
    </button>`;
  }).join("");

  container.innerHTML = `<div class="cat-chart-layout">
    <svg class="donut-svg" viewBox="0 0 180 180" role="img" aria-label="邮件分类分布环形图">
      <g transform="rotate(-90 ${cx} ${cy})">${slices}</g>
      <text class="donut-center-num" x="${cx}" y="${cy + 4}">${total}</text>
      <text class="donut-center-lbl" x="${cx}" y="${cy + 22}">封邮件</text>
    </svg>
    <div class="cat-legend-list">${legendRows}</div>
  </div>`;

  $$("[data-pick]", container).forEach(el => el.addEventListener("click", () => onPick(el.dataset.pick)));
}

/* ---------- 仪表盘 ---------- */

async function renderDashboard() {
  const el = $("#view-dashboard");
  el.innerHTML = `<h2>仪表盘</h2><div class="empty">加载中…</div>`;
  let d, governanceStatus;
  try { [d, governanceStatus] = await Promise.all([api("/overview"), api("/governance/status")]); }
  catch (e) { el.innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
  const s = d.stats;
  const statCards = [
    { k: "accent", n: s.today, l: "今日新邮件", i: "inbox", jump: "all" },
    { k: "", n: s.unread, l: "未读", i: "dot", jump: "unread" },
    { k: "warn", n: s.today_otp, l: "今日验证码", i: "key", jump: "otp" },
    { k: "danger", n: s.important_unread, l: "未读重要/安全", i: "star", jump: "important" },
    { k: "", n: s.total, l: "邮件总数", i: "chart", jump: "all" },
  ];
  el.innerHTML = `
    <h2>仪表盘</h2>
    ${governanceCardHtml(governanceStatus)}
    <div class="grid stat-row">
      ${statCards.map(c => `<div class="card stat-card clickable ${c.k}" data-jump="${c.jump}" tabindex="0" role="button" title="点击查看明细">
        <span class="stat-ico">${ico(c.i, 18)}</span>
        <div class="num">${c.n}</div><div class="lbl">${c.l}</div>
      </div>`).join("")}
    </div>
    <div class="grid dash-grid">
      <div class="card"><h3>${ico("chart")} 近 14 天邮件量 <small>点击图例可筛选分类</small></h3><div id="chart-daily" class="chart"></div></div>
      <div class="card"><h3>${ico("pie")} 分类分布 <small>点击类目直达收件箱</small></h3><div id="chart-cat" class="chart"></div></div>
    </div>
    <div class="grid dash-grid" style="margin-top:16px">
      <div class="card">
        <h3>${ico("star")} 重要与风险邮件</h3>
        <div class="mail-list" id="dash-important">
          ${d.important.length ? d.important.map(m => mailRowHtml(m, { selectable: false })).join("") : `<div class="empty">暂无重要邮件 ✨</div>`}
        </div>
      </div>
      <div class="card">
        <h3>${ico("news")} 今日晨报 ${d.ai_enabled ? `<button id="btn-gen-digest" class="btn sm" style="margin-left:auto">重新生成</button>` : ""}</h3>
        ${d.digest
          ? `<div class="digest-day">${esc(d.digest.day)}</div><div class="digest-md">${miniMd(d.digest.content)}</div>`
          : `<div class="empty">${d.ai_enabled ? "尚未生成，每天早晨自动生成" : "在设置中启用 AI 后可自动生成每日晨报"}</div>`}
      </div>
    </div>`;

  bindGovernanceRun(el, renderDashboard);
  bindMailRows(el);
  $$("[data-jump]", el).forEach(card => {
    const go = () => {
      const j = card.dataset.jump;
      if (j === "otp") location.hash = "#/otp";
      else if (j === "unread") jumpToInbox({ unread: 1 });
      else if (j === "important") jumpToInbox({ attention: 1, unread: 1 });
      else jumpToInbox({});
    };
    card.addEventListener("click", go);
    card.addEventListener("keydown", ev => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); go(); } });
  });

  $("#btn-gen-digest")?.addEventListener("click", async ev => {
    ev.target.disabled = true; ev.target.textContent = "生成中…";
    try { await api("/digest/generate", { method: "POST" }); toast("晨报已生成"); renderDashboard(); }
    catch (e) { toast(e.message, true); ev.target.disabled = false; ev.target.textContent = "重新生成"; }
  });

  renderDailySvgChart($("#chart-daily"), d.days || [], d.daily || []);
  renderCategoryDonutChart($("#chart-cat"), s.by_category || {}, cat => jumpToInbox({ category: cat }));
}

/* ---------- 收件箱 ---------- */

function bindSelection(root, onChange = () => {}) {
  const all = $(".sel-all-box", root);
  const boxes = $$(".sel-row", root);
  const selected = new Set();
  const sync = () => {
    if (all) {
      all.checked = boxes.length > 0 && selected.size === boxes.length;
      all.indeterminate = selected.size > 0 && selected.size < boxes.length;
      all.disabled = !boxes.length;
    }
    onChange(selected, boxes.length);
  };
  boxes.forEach(cb => {
    cb.addEventListener("click", ev => ev.stopPropagation());
    cb.addEventListener("change", () => {
      cb.checked ? selected.add(+cb.dataset.id) : selected.delete(+cb.dataset.id);
      cb.closest(".mail-row, .review-card")?.classList.toggle("selected", cb.checked);
      sync();
    });
  });
  all?.addEventListener("change", () => {
    const on = all.checked;
    boxes.forEach(cb => {
      cb.checked = on;
      on ? selected.add(+cb.dataset.id) : selected.delete(+cb.dataset.id);
      cb.closest(".mail-row, .review-card")?.classList.toggle("selected", on);
    });
    sync();
  });
  sync();
  return selected;
}

function selAllHtml(label = "全选") {
  return `<label class="sel-all"><input type="checkbox" class="sel-all-box"> ${label}</label>`;
}

function mailRowHtml(m, opts = {}) {
  const selectable = opts.selectable !== false;
  const sender = safeSenderDisplay(m);
  const snip = dedupeSnippet(m.subject, m.summary, m.snippet);
  const riskPill = m.risk_level === "high" ? `<span class="badge risk-high">高危</span>`
    : m.risk_level === "medium" ? `<span class="badge risk-medium">中危</span>` : "";
  return `
  <div class="mail-row ${m.unread ? "unread" : ""}" data-id="${m.id}" tabindex="0">
    ${selectable ? `<input type="checkbox" class="m-check sel-row" data-id="${m.id}" aria-label="选择这封邮件">` : ""}
    <span class="acc-dot" style="background:${esc(m.account_color || "#1a73e8")}" title="${esc(m.account_name || "")}"></span>
    <span class="m-sender ${sender.warn ? "spoofed" : ""}" title="${esc(sender.title)}">${sender.warn ? "⚠ " : ""}${esc(sender.text)}</span>
    <span class="m-main">
      ${catBadge(m)}
      ${riskPill}
      ${m.otp_code && !isRiskyMessage(m) ? `<span class="m-otp" data-otp="${esc(m.otp_code)}" title="点击复制">${esc(m.otp_code)}</span>` : ""}
      <span class="m-subject">${esc(m.subject || "(无主题)")}</span>
      ${snip ? `<span class="m-snippet">${esc(snip)}</span>` : ""}
    </span>
    ${m.has_attach ? `<span class="m-attach" title="含附件">📎</span>` : ""}
    <span class="m-time">${fmtTime(m.date_ts)}</span>
  </div>`;
}

function bindMailRows(root) {
  $$(".mail-row", root).forEach(row => {
    row.addEventListener("click", () => openMail(+row.dataset.id));
    row.addEventListener("keydown", ev => {
      if (ev.target === row && (ev.key === "Enter" || ev.key === " ")) {
        ev.preventDefault();
        openMail(+row.dataset.id);
      }
    });
  });
  $$(".m-otp", root).forEach(o => o.addEventListener("click", ev => {
    ev.stopPropagation(); copyText(o.dataset.otp);
  }));
}

function updateBatchBar() {
  const bar = $("#batch-bar");
  if (!bar) return;
  const n = inboxState.allMatching ? inboxState.total : inboxState.selected.size;
  bar.classList.toggle("has-selection", n > 0);
  $$("[data-batch]", bar).forEach(b => { b.disabled = !n; });
  const catBtn = $("#btn-batch-cat");
  if (catBtn) catBtn.disabled = !n;
  const info = $("#batch-info");
  const pageAll = inboxState.pageIds.length > 0 && inboxState.selected.size === inboxState.pageIds.length;
  if (inboxState.allMatching) {
    info.innerHTML = `已选择全部 <b>${inboxState.total}</b> 封 <button class="link-btn" id="sel-clear">取消选择</button>`;
  } else if (pageAll && inboxState.total > inboxState.pageIds.length) {
    info.innerHTML = `已选本页 <b>${n}</b> 封 <button class="link-btn" id="sel-matching">选择全部 ${inboxState.total} 封</button>`;
  } else {
    info.innerHTML = n ? `已选 <b>${n}</b> 封` : `<span class="faint">勾选邮件可批量操作</span>`;
  }
  $("#sel-matching")?.addEventListener("click", () => { inboxState.allMatching = true; updateBatchBar(); });
  $("#sel-clear")?.addEventListener("click", () => {
    inboxState.allMatching = false;
    const all = $(".sel-all-box", bar);
    if (all) { all.checked = false; all.dispatchEvent(new Event("change")); }
  });
}

function hasActiveInboxFilters() {
  return !!(inboxState.category || inboxState.account || inboxState.unread !== -1
    || inboxState.hasAttach !== -1 || inboxState.risk || inboxState.attention === 1 || inboxState.q);
}

async function renderInbox() {
  const el = $("#view-inbox");
  const [accounts, governanceStatus] = await Promise.all([
    api("/accounts").catch(() => []),
    api("/governance/status").catch(() => ({ pending: 0, last_run: null })),
  ]);
  const cats = ["", ...inboxCategories()];
  el.innerHTML = `
    <h2>收件箱 <small style="color:var(--faint);font-size:12px">快捷键：/ 搜索 · j/k 移动 · Enter 打开 · ? 更多</small></h2>
    ${governanceCompactHtml(governanceStatus)}
    <div class="toolbar">
      <div class="chips">${cats.map(c => {
        const isActive = c === "" ? (!inboxState.category && inboxState.attention !== 1) : inboxState.category === c;
        return `<button class="chip ${isActive ? "active" : ""}" data-cat="${esc(c)}">${esc(c || "全部")}</button>`;
      }).join("")}
      </div>
      <div class="spacer"></div>
      <div class="chips chips-quick">
        <button class="chip ${inboxState.attention === 1 ? "active" : ""}" id="f-attention" title="重要、安全、可疑及高重要度邮件">⭐ 重要/安全</button>
        <button class="chip ${inboxState.hasAttach === 1 ? "active" : ""}" id="f-attach" title="仅看含附件邮件">📎 含附件</button>
        <button class="chip chip-warn ${inboxState.risk === "any" ? "active" : ""}" id="f-risk" title="仅看检出风险的邮件">⚠ 有风险</button>
      </div>
      <select id="f-account" aria-label="按账户筛选"><option value="0">全部账户</option>
        ${accounts.map(a => `<option value="${a.id}" ${inboxState.account === a.id ? "selected" : ""}>${esc(a.name)}</option>`).join("")}
      </select>
      <select id="f-unread" aria-label="按已读状态筛选">
        <option value="-1">全部状态</option>
        <option value="1" ${inboxState.unread === 1 ? "selected" : ""}>未读</option>
        <option value="0" ${inboxState.unread === 0 ? "selected" : ""}>已读</option>
      </select>
      <span class="search-wrap">
        <input type="search" id="f-q" placeholder="搜索主题 / 发件人 / 摘要…" value="${esc(inboxState.q)}" aria-label="搜索邮件">
        <button type="button" class="search-clear ${inboxState.q ? "" : "hidden"}" id="f-q-clear" title="清空搜索" aria-label="清空搜索">✕</button>
      </span>
      ${hasActiveInboxFilters() ? `<button class="link-btn" id="f-reset">重置筛选</button>` : ""}
    </div>
    <div class="toolbar sel-bar" id="batch-bar">
      ${selAllHtml("全选本页")}
      <span class="sel-info" id="batch-info"></span>
      <button class="btn sm" data-batch="read">标为已读</button>
      <button class="btn sm" data-batch="unread">标为未读</button>
      <span class="batch-cat-group">
        <select id="batch-cat" aria-label="目标分类">${(META.categories || []).map(c => `<option value="${esc(c)}">${esc(c)}</option>`).join("")}</select>
        <button class="btn sm" id="btn-batch-cat" disabled>改分类</button>
      </span>
      <button class="btn sm danger" data-batch="delete">删除(仅本地)</button>
      <button class="btn sm danger" data-batch="delete-server">删除(含服务器)</button>
      <div class="spacer"></div>
      <button class="btn sm" id="btn-clean-otp">🧹 清理验证码</button>
    </div>
    <div id="mail-container"><div class="empty">加载中…</div></div>`;

  bindGovernanceRun(el, renderInbox);
  $$(".chip[data-cat]", el).forEach(ch => ch.addEventListener("click", () => {
    inboxState.category = ch.dataset.cat; inboxState.attention = 0; inboxState.page = 1; renderInbox();
  }));
  $("#f-attention").addEventListener("click", () => {
    inboxState.attention = inboxState.attention === 1 ? 0 : 1;
    if (inboxState.attention === 1) inboxState.category = "";
    inboxState.page = 1; renderInbox();
  });
  $("#f-attach").addEventListener("click", () => {
    inboxState.hasAttach = inboxState.hasAttach === 1 ? -1 : 1; inboxState.page = 1; renderInbox();
  });
  $("#f-risk").addEventListener("click", () => {
    inboxState.risk = inboxState.risk === "any" ? "" : "any"; inboxState.page = 1; renderInbox();
  });
  $("#f-reset")?.addEventListener("click", () => {
    inboxState.category = ""; inboxState.account = 0; inboxState.unread = -1;
    inboxState.hasAttach = -1; inboxState.risk = ""; inboxState.attention = 0;
    inboxState.q = ""; inboxState.page = 1;
    renderInbox();
  });
  $("#f-account").addEventListener("change", ev => { inboxState.account = +ev.target.value; inboxState.page = 1; loadMails(); });
  $("#f-unread").addEventListener("change", ev => { inboxState.unread = +ev.target.value; inboxState.page = 1; loadMails(); });
  let qTimer;
  $("#f-q").addEventListener("input", ev => {
    const val = ev.target.value;
    $("#f-q-clear")?.classList.toggle("hidden", !val);
    clearTimeout(qTimer);
    qTimer = setTimeout(() => { inboxState.q = val.trim(); inboxState.page = 1; loadMails(); }, 350);
  });
  $("#f-q-clear")?.addEventListener("click", () => {
    $("#f-q").value = ""; $("#f-q-clear").classList.add("hidden");
    inboxState.q = ""; inboxState.page = 1; loadMails(); $("#f-q").focus();
  });
  $$("[data-batch]", el).forEach(b => b.addEventListener("click", () => doBatch(b.dataset.batch)));
  $("#btn-batch-cat").addEventListener("click", doBatchCategory);
  $("#btn-clean-otp").addEventListener("click", cleanOtpDialog);
  loadMails();
}

function inboxFilterParams(extra = {}) {
  const params = {
    ...categoryQuery(inboxState.category),
    account: inboxState.account,
    unread: inboxState.unread,
    has_attach: inboxState.hasAttach,
    risk: inboxState.risk,
    q: inboxState.q,
    ...extra,
  };
  if (inboxState.attention === 1) params.attention = 1;
  return new URLSearchParams(params);
}

async function loadMails() {
  const box = $("#mail-container");
  inboxState.selected = new Set(); inboxState.allMatching = false;
  inboxState.pageIds = []; inboxState.total = 0; inboxState.focusIdx = -1;
  let allBox = $("#batch-bar .sel-all-box");
  if (allBox) {
    const fresh = allBox.cloneNode(true);
    allBox.replaceWith(fresh);
    allBox = fresh;
    allBox.checked = false; allBox.indeterminate = false; allBox.disabled = false;
  }
  updateBatchBar();
  const p = inboxFilterParams({ page: inboxState.page, page_size: 40 });
  let d;
  try { d = await api("/messages?" + p); } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
  if (!d.items.length) {
    box.innerHTML = `<div class="empty"><div class="big">🍃</div>没有符合条件的邮件${META.accounts === 0 ? "，先去「账户」页添加邮箱吧" : ""}</div>`;
    if (allBox) allBox.disabled = true;
    return;
  }
  inboxState.total = d.total;
  inboxState.pageIds = d.items.map(m => m.id);
  const pages = Math.ceil(d.total / 40);
  box.innerHTML = `<div class="mail-list">${d.items.map(mailRowHtml).join("")}</div>
    <div class="pager">
      <button class="btn sm" id="pg-prev" ${inboxState.page <= 1 ? "disabled" : ""}>‹ 上一页</button>
      <span>${inboxState.page} / ${pages}（共 ${d.total} 封）</span>
      <button class="btn sm" id="pg-next" ${inboxState.page >= pages ? "disabled" : ""}>下一页 ›</button>
    </div>`;
  bindMailRows(box);
  inboxState.selected = bindSelection($("#view-inbox"), selected => {
    if (inboxState.allMatching && selected.size < inboxState.pageIds.length) inboxState.allMatching = false;
    updateBatchBar();
  });
  $("#pg-prev").addEventListener("click", () => { inboxState.page--; loadMails(); });
  $("#pg-next").addEventListener("click", () => { inboxState.page++; loadMails(); });
}

async function resolveSelectedIds() {
  if (!inboxState.allMatching) return [...inboxState.selected];
  const r = await api("/messages/ids?" + inboxFilterParams());
  if (r.total > r.ids.length) toast(`一次最多处理 ${r.limit} 封，本次处理最新的 ${r.ids.length} 封`);
  return r.ids;
}

async function batchInChunks(ids, body) {
  const total = { count: 0, blocked: [], errors: [] };
  for (let i = 0; i < ids.length; i += 500) {
    const r = await api("/messages/batch", { method: "POST", body: { ...body, ids: ids.slice(i, i + 500) } });
    total.count += r.count || 0;
    total.blocked.push(...(r.blocked || []));
    total.errors.push(...(r.errors || []));
  }
  return total;
}

async function doBatch(action) {
  let ids;
  try { ids = await resolveSelectedIds(); } catch (e) { toast(e.message, true); return; }
  if (!ids.length) return;
  const server = action === "delete-server";
  const act = server ? "delete" : action;
  if (act === "delete" && !confirm(`确认删除选中的 ${ids.length} 封邮件？${server ? "\n（将同时从邮箱服务器永久删除，不可撤销）" : "（移入回收站，可恢复）"}`)) return;
  try {
    const r = await batchInChunks(ids, { action: act, server, confirmed: true });
    let msg = `已处理 ${r.count} 封`;
    if (r.blocked.length) msg += `，${r.blocked.length} 封被安全策略保护未删除`;
    if (r.errors.length) msg += `，部分失败: ${r.errors[0]}`;
    toast(msg);
    loadMails(); refreshBadge();
  } catch (e) { toast(e.message, true); }
}

async function doBatchCategory() {
  let ids;
  try { ids = await resolveSelectedIds(); } catch (e) { toast(e.message, true); return; }
  if (!ids.length) return;
  const category = $("#batch-cat").value;
  try {
    let count = 0, skipped = 0, skippedReason = "";
    for (let i = 0; i < ids.length; i += 500) {
      const r = await api("/messages/batch-category", { method: "POST", body: { ids: ids.slice(i, i + 500), category } });
      count += r.count || 0;
      skipped += r.skipped || 0;
      if (r.skipped_reason) skippedReason = r.skipped_reason;
    }
    if (skipped > 0 && count > 0) {
      toast(`已将 ${count} 封邮件归类为「${category}」；跳过 ${skipped} 封（${skippedReason || "中高风险或可疑邮件"}）`, true);
    } else if (skipped > 0 && count === 0) {
      toast(`未修改分类：跳过 ${skipped} 封（${skippedReason || "中高风险或可疑邮件需逐封确认"}）`, true);
    } else {
      toast(`已将 ${count} 封邮件归类为「${category}」`);
    }
    loadMails(); refreshBadge();
  } catch (e) { toast(e.message, true); }
}

function cleanOtpDialog() {
  openModal(`
    <h3>${ico("broom")} 清理验证码邮件</h3>
    <label class="field"><span>清理范围</span>
      <select id="cl-days">
        <option value="1">1 天前的</option>
        <option value="3" selected>3 天前的</option>
        <option value="7">7 天前的</option>
        <option value="0">全部验证码邮件</option>
      </select></label>
    <label class="switch"><input type="checkbox" id="cl-server"> 同时从邮箱服务器永久删除（不可撤销）</label>
    <p style="font-size:12px;color:var(--faint);margin-top:8px">不勾选时仅移入回收站，可随时恢复。带附件或判为重要的邮件会被自动保护。</p>
    <div class="ops">
      <button class="btn" id="cl-cancel">取消</button>
      <button class="btn danger" id="cl-go">清理</button>
    </div>`);
  $("#cl-cancel").addEventListener("click", closeModal);
  $("#cl-go").addEventListener("click", async () => {
    const days = +$("#cl-days").value, server = $("#cl-server").checked;
    closeModal();
    try {
      const r = await api("/clean", { method: "POST", body: { category: "验证码", older_days: days, server, confirmed: true } });
      toast(`已清理 ${r.count} 封` + (r.blocked?.length ? `，${r.blocked.length} 封被保护` : "") + (r.errors?.length ? `（部分服务器删除失败）` : ""));
      loadMails();
    } catch (e) { toast(e.message, true); }
  });
}

/* ---------- 邮件详情抽屉（含人工纠偏 + 三省六部溯源） ---------- */

function closeDrawer() {
  $("#drawer").classList.add("hidden");
  $("#drawer-mask").classList.add("hidden");
  if (lastDrawerOpener && lastDrawerOpener.isConnected) {
    lastDrawerOpener.focus();
  }
  lastDrawerOpener = null;
  refreshBadge();
}

function renderEvidenceChips(ev) {
  if (!ev || typeof ev !== "object") return "";
  const chips = [];
  for (const [k, label] of Object.entries(EVIDENCE_LABELS)) {
    if (k in ev) {
      const on = !!ev[k];
      const cls = on ? (k === "prompt_injection" ? "ev-chip danger" : "ev-chip on") : "ev-chip";
      if (on) chips.push(`<span class="${cls}">${esc(label)}</span>`);
    }
  }
  if (ev.rule_category) chips.push(`<span class="ev-chip">规则初判：${esc(ev.rule_category)}</span>`);
  if (ev.sender_kind === "automated") chips.push(`<span class="ev-chip">自动发件人</span>`);
  return chips.length ? `<div class="ev-chips">${chips.join("")}</div>` : `<span class="faint">无额外特征信号</span>`;
}

// 后端在同步时已把退订目标规范化为 `https://<主机><路径>`（不含端口与账号，校验规则只在后端一处维护）；
// 这里只截出主机用于展示，不做 IDNA / Unicode 解码。
function unsubscribeTargetHost(target) {
  const match = /^https:\/\/([^/?#]+)/.exec(String(target || ""));
  return match ? match[1] : "";
}

// 含 xn-- 标签或任何非 ASCII 字符的主机都提示核对（同形字欺骗风险最高的就是这两类）。
function needsIdnNotice(host) {
  return /[^\x00-\x7f]/.test(host) || host.toLowerCase().split(".").some(label => label.startsWith("xn--"));
}

function unsubscribeHostHtml(host) {
  return `<code>${esc(host)}</code>${needsIdnNotice(host) ? `<em>国际化域名，请核对</em>` : ""}`;
}

function externalUnsubscribeLink(target, label) {
  return `<a class="btn sm" href="${esc(target)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
}

const UNSUBSCRIBE_PRIVACY_TEXT = "对方服务器会看到 MailHub 服务器的公网 IP，并能确认该邮箱收到过这封邮件；请求不包含邮件正文。";

function renderUnsubscribeArea(m, risky) {
  if (risky) return "";
  const kind = m.unsubscribe_kind || "";
  const target = String(m.unsubscribe_target || "");
  const host = unsubscribeTargetHost(target);
  const section = inner => `<section class="d-unsubscribe" id="d-unsubscribe">${inner}</section>`;
  const doneTs = Number(m.unsubscribed_ts || 0);
  if (doneTs > 0) {
    return section(`<strong>退订状态</strong><span class="unsub-status">✓ 已于 ${esc(fmtDateTime(doneTs))} 提交一键退订${host ? `（${esc(host)}）` : ""}</span>`);
  }
  if (kind === "one_click" && host) {
    return section(`<strong>邮件列表退订</strong><span>目标：${unsubscribeHostHtml(host)}</span>
      <button class="btn sm primary" id="d-unsubscribe-start">一键退订 →</button>
      ${externalUnsubscribeLink(target, "在外部浏览器打开 ↗")}
      <small>确认后由 MailHub 服务器直连发送 RFC 8058 退订请求，不经过系统代理；${UNSUBSCRIBE_PRIVACY_TEXT}若当前网络必须经代理才能上网，请改用外部浏览器打开。</small>`);
  }
  if (kind === "https_link" && host) {
    return section(`<strong>邮件列表退订</strong><span>网页退订：${unsubscribeHostHtml(host)}</span>
      ${externalUnsubscribeLink(target, "在外部浏览器打开 ↗")}
      <small>该邮件仅提供网页退订链接，不支持自动一键退订。链接可能包含识别令牌，打开后由外部网站处理，请先核对上面的主机。</small>`);
  }
  if (kind === "mailto") {
    return section(`<strong>邮件列表退订</strong><span>该邮件仅提供发信退订（mailto），MailHub 不会代发邮件，请在原邮箱客户端处理。</span>`);
  }
  if (Number(m.unsubscribe || 0) === 1) {
    return section(`<strong>邮件列表退订</strong><span>该邮件含退订头，但没有可用的安全退订地址；请在正文底部或原邮箱客户端操作。</span>`);
  }
  return "";
}

function unsubscribeErrorText(error) {
  if (error.status === 409 && error.code === "in_progress") return "这封邮件的退订请求正在处理中，请勿重复提交。";
  if (error.status === 409 && error.code === "confirm_required") return "请先确认这次不可逆的退订操作。";
  if (error.status === 429) return `退订操作过于频繁，请 ${Math.max(1, error.retryAfter || 1)} 秒后再试。`;
  if (error.status === 502) return "退订服务器暂时失败，请稍后重试，或点「在外部浏览器打开」自行退订。";
  if (error.status === 504) return "安全直连退订超时；如果当前网络必须经代理，请点「在外部浏览器打开」自行退订。";
  if (error.status === 403) return error.message || "安全策略禁止这封邮件自动退订。";
  return error.message || "退订失败，请稍后重试。";
}

function openUnsubscribeConfirm(id, message) {
  const host = unsubscribeTargetHost(message.unsubscribe_target);
  if (!host || isRiskyMessage(message) || message.unsubscribe_kind !== "one_click") return;
  const sender = message.sender_addr || "(未知)";
  const displayName = message.sender_name && message.sender_name !== message.sender_addr
    ? `<span class="faint">（显示名：${esc(message.sender_name)}）</span>` : "";
  openModal(`<h3>确认一键退订？</h3>
    <p><b>真实发件人：</b><code>${esc(sender)}</code>${displayName}</p>
    <p><b>目标主机：</b>${unsubscribeHostHtml(host)}</p>
    <p><b>不可逆：</b>确认后 MailHub 服务器会直接向该主机发送 RFC 8058 一键退订请求（POST），无法撤销。</p>
    <p><b>隐私：</b>${UNSUBSCRIBE_PRIVACY_TEXT}</p>
    <div class="ops"><button class="btn" id="d-unsubscribe-cancel">取消</button><button class="btn primary" id="d-unsubscribe-confirm">确认退订</button></div>`);
  $("#d-unsubscribe-cancel").addEventListener("click", closeModal);
  $("#d-unsubscribe-confirm").addEventListener("click", async ev => {
    const confirmBtn = ev.currentTarget;
    // 请求发出后不可撤回：锁住弹窗（取消 / Esc / 点遮罩都不再关闭），避免用户误以为能中止
    modalBusy = true;
    confirmBtn.disabled = true;
    confirmBtn.textContent = "提交中…";
    $("#d-unsubscribe-cancel").disabled = true;
    const startBtn = $("#d-unsubscribe-start");
    if (startBtn) startBtn.disabled = true;
    let result = null, failure = null;
    try {
      result = await api(`/messages/${id}/unsubscribe`, { method: "POST", body: { confirmed: true } });
    } catch (error) {
      failure = error;
    } finally {
      modalBusy = false;
    }
    if (confirmBtn.isConnected) closeModal();
    if (failure) {
      if (startBtn?.isConnected) startBtn.disabled = false;
      toast(unsubscribeErrorText(failure), true);
      return;
    }
    toast(result.already_unsubscribed ? "这封邮件已经退订。" : `已向 ${result.host} 提交退订请求。`);
    // 只在抽屉仍显示同一封邮件时刷新，不打扰用户已切换到的其他邮件
    const drawer = $("#drawer");
    if (!drawer.classList.contains("hidden") && drawer.dataset.mailId === String(id)) await openMail(id);
  });
}

async function openMail(id) {
  const drawer = $("#drawer"), mask = $("#drawer-mask");
  const wasHidden = drawer.classList.contains("hidden");
  if (wasHidden) {
    const active = document.activeElement;
    const fallbackOpener = $(`.mail-row[data-id="${id}"], [data-open="${id}"], [data-otp-open="${id}"]`);
    lastDrawerOpener = (active && active !== document.body && active !== document.documentElement)
      ? active : fallbackOpener;
  }
  let m;
  try { m = await api(`/messages/${id}`); } catch (e) { toast(e.message, true); return; }
  drawer.dataset.mailId = String(id);
  if (m.unread) {
    $$(`.mail-row[data-id="${id}"]`).forEach(row => row.classList.remove("unread"));
    refreshBadge();
  }
  const spoofed = isSpoofedSenderName(m);
  const risky = isRiskyMessage(m);
  const srcLabel = SOURCE_LABELS[m.governance_source] || m.governance_source || "本地规则";
  const senderDom = (m.sender_addr || "").split("@")[1] || "";

  drawer.innerHTML = `
    <div class="d-head">
      <div class="d-sub">${esc(m.subject || "(无主题)")}</div>
      <div class="d-meta">
        <span id="d-cat">${catBadge(m)}</span>
        <span title="真实发件人地址"><strong>${esc(m.sender_addr || "(未知)")}</strong>${m.sender_name && m.sender_name !== m.sender_addr ? `（显示名：${esc(m.sender_name)}${spoofed ? " ⚠与域不符" : ""}）` : ""}</span>
        <span>${fmtDateTime(m.date_ts)}</span>
        <span style="color:${esc(m.account_color)}">● ${esc(m.account_name)}</span>
        ${m.has_attach ? "<span>📎 有附件（请去原邮箱下载）</span>" : ""}
      </div>
      ${m.summary ? `<div class="d-meta" style="margin-top:6px">摘要：${esc(m.summary)}${m.confidence ? `（置信度 ${(m.confidence * 100).toFixed(0)}%）` : ""}</div>` : ""}
      <details class="d-gov-trace" id="d-gov-trace">
        <summary>
          <span>三省六部裁决溯源</span>
          ${m.governance_ministry ? `<span class="badge cat-通知">${esc(m.governance_ministry)}</span>` : ""}
          <span class="badge cat-未分类">${esc(srcLabel)}</span>
          <span style="font-weight:400;color:var(--muted)">${esc(m.governance_reason || m.ai_reason || "点击查看详细证据与轨迹")}</span>
        </summary>
        <div class="d-gov-trace-body" id="d-gov-trace-body"><span class="faint">加载决策轨迹…</span></div>
      </details>
      ${m.risk_level && m.risk_level !== "none" ? `<div class="risk-banner risk-${esc(m.risk_level)}" id="d-risk-banner">⚠ 风险等级 ${esc(m.risk_level)}：${esc(m.risk_reasons || "")}<br><small>本站不会自动访问其中的链接或打开附件</small></div>` : ""}
    </div>
    ${m.body_truncated ? `<div class="d-truncated-banner">这封邮件较大，本地只同步了开头部分（前 1MB 正文）；查看完整内容或附件请前往原邮箱网页版。</div>` : ""}
    <div class="d-cat-bar">
      <span>修正分类</span>
      <select id="d-fix-cat" aria-label="修改邮件分类">${(META.categories || []).map(c =>
        `<option value="${esc(c)}" ${m.category === c ? "selected" : ""}>${esc(c)}</option>`).join("")}</select>
      ${m.sender_addr ? `<select id="d-fix-rule" aria-label="是否同时创建规则">
        <option value="">仅改本封</option>
        <option value="sender">以后同发件人都归此类</option>
        ${senderDom ? `<option value="domain">以后 @${esc(senderDom)} 都归此类</option>` : ""}
      </select>` : ""}
      ${(m.risk_level && m.risk_level !== "none") || m.category === "可疑" ? `<label class="inline-chk"><input type="checkbox" id="d-clear-risk"> 清除风险标记</label>` : ""}
      <button class="btn sm primary" id="d-fix-go">应用</button>
    </div>
    ${m.category === "账单" ? `<div class="d-bill-tier" id="d-bill-row">
      <span>账单等级</span>
      <div class="seg" role="group" aria-label="账单等级">${BILL_TIERS.map(t =>
        `<button class="seg-btn ${m.bill_tier === t ? "active" : ""}" data-bill-tier="${t}">${t}</button>`).join("")}</div>
      <label class="d-bill-similar"><input type="checkbox" id="d-bill-similar" checked> 同类邮件以后都这样</label>
    </div>` : ""}
    ${m.otp_code && !risky ? `<div class="d-otp-line"><span>验证码</span><span class="code">${esc(m.otp_code)}</span>
      <button class="btn sm" id="d-copy-otp">复制</button></div>` : ""}
      ${renderUnsubscribeArea(m, risky)}
    <div class="d-ops">
      <button class="btn sm" id="d-unread">标为未读</button>
      <button class="btn sm danger" id="d-del">删除(仅本地)</button>
      <button class="btn sm danger" id="d-del-server">删除(含服务器)</button>
      <div style="flex:1"></div>
      <button class="btn sm" id="d-close">关闭 ✕ (Esc)</button>
    </div>
    <div class="d-body" id="d-body"></div>`;

  // 懒加载三省六部裁决历史
  let traceLoaded = false;
  $("#d-gov-trace").addEventListener("toggle", async ev => {
    if (!ev.target.open || traceLoaded) return;
    traceLoaded = true;
    const box = $("#d-gov-trace-body");
    try {
      const data = await api(`/messages/${id}/decisions`);
      const list = data.decisions || [];
      if (!list.length) {
        box.innerHTML = `<div class="faint">当前主责：${esc(data.current.governance_ministry || "未分配")} · 来源：${esc(SOURCE_LABELS[data.current.governance_source] || data.current.governance_source || "本地规则")}（尚无历史裁决批次记录）</div>`;
        return;
      }
      box.innerHTML = list.map((it, idx) => `
        <div class="trace-item">
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:4px">
            <strong>#${list.length - idx}</strong>
            <span class="badge cat-通知">${esc(it.ministry)}</span>
            <span>${esc(it.category_before || "未分类")} → <b>${esc(it.category_after)}</b></span>
            <span class="faint">${esc(SOURCE_LABELS[it.source] || it.source)} · 置信度 ${(Number(it.confidence || 0) * 100).toFixed(0)}%${it.fallback ? " · 已回退" : ""}</span>
            <span style="margin-left:auto" class="faint">${fmtDateTime(it.ts)}</span>
          </div>
          <div style="color:var(--muted);margin-bottom:5px">${esc(it.reason || "")}</div>
          ${renderEvidenceChips(it.evidence)}
        </div>`).join("");
    } catch (e) {
      box.innerHTML = `<div class="err">${esc(e.message)}</div>`;
    }
  });

  // 人工修正分类
  $("#d-fix-go").addEventListener("click", async ev => {
    const targetCat = $("#d-fix-cat").value;
    const createRule = $("#d-fix-rule")?.value || "";
    const clearRisk = !!$("#d-clear-risk")?.checked;
    ev.target.disabled = true;
    try {
      const r = await api(`/messages/${id}/category`, {
        method: "POST",
        body: { category: targetCat, create_rule: createRule, clear_risk: clearRisk },
      });
      toast(`已修正为「${r.display_category}」` + (r.rule_id ? `并建立规则 #${r.rule_id}` : "") + "（可在审计日志撤销）");
      openMail(id);
      if (!$("#view-inbox").classList.contains("hidden")) loadMails();
      if (!$("#view-safety").classList.contains("hidden")) renderSafety();
      refreshBadge();
    } catch (e) {
      toast(e.message, true);
      ev.target.disabled = false;
    }
  });

  // HTML 正文放进全沙箱 iframe，默认拦截外部图片
  const body = $("#d-body");
  if (m.body_html) {
    const renderHtml = allowRemote => {
      body.innerHTML = "";
      if (!allowRemote) {
        const bar = document.createElement("div");
        bar.className = "remote-bar";
        bar.innerHTML = `<span>已拦截外部图片（防追踪像素泄露阅读行为与 IP）</span>
          <button class="btn sm" id="d-load-img">仍要加载</button>`;
        body.appendChild(bar);
      }
      const csp = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:${allowRemote ? " https:" : ""}; style-src 'unsafe-inline'">`;
      const iframe = document.createElement("iframe");
      iframe.setAttribute("sandbox", "");
      iframe.setAttribute("referrerpolicy", "no-referrer");
      iframe.srcdoc = csp + `<base target="_blank"><meta charset="utf-8"><style>body{font-family:sans-serif;margin:16px;word-break:break-word}img{max-width:100%}</style>` + m.body_html;
      body.appendChild(iframe);
      $("#d-load-img")?.addEventListener("click", () => renderHtml(true));
    };
    renderHtml(false);
  } else {
    body.innerHTML = `<pre class="plain">${esc(m.body_text || "(无内容)")}</pre>`;
  }

  drawer.classList.remove("hidden"); mask.classList.remove("hidden");
  mask.onclick = closeDrawer;
  $("#d-close").addEventListener("click", closeDrawer);
  $("#d-copy-otp")?.addEventListener("click", () => copyText(m.otp_code));
  $("#d-unsubscribe-start")?.addEventListener("click", () => openUnsubscribeConfirm(id, m));
  if (wasHidden) $("#d-close")?.focus();

  $$("[data-bill-tier]", drawer).forEach(b => b.addEventListener("click", async () => {
    const tier = b.dataset.billTier;
    if (tier === m.bill_tier) return;
    try {
      const r = await api(`/messages/${id}/bill-tier`, {
        method: "POST", body: { tier, similar: $("#d-bill-similar").checked },
      });
      m.bill_tier = tier;
      $$("[data-bill-tier]", drawer).forEach(x => x.classList.toggle("active", x.dataset.billTier === tier));
      $("#d-cat").innerHTML = catBadge(m);
      toast(`已设为${tier}账单` + (r.similar_updated ? `，同类 ${r.similar_updated} 封已一并更新` : ""));
      if (!$("#view-inbox").classList.contains("hidden")) loadMails();
    } catch (e) { toast(e.message, true); }
  }));

  $("#d-unread").addEventListener("click", async () => {
    await api("/messages/batch", { method: "POST", body: { ids: [id], action: "unread", server: false } }).catch(() => {});
    toast("已标为未读"); closeDrawer();
    if (!$("#view-inbox").classList.contains("hidden")) loadMails();
  });

  const del = async server => {
    if (!confirm(server ? "永久删除？将同时从邮箱服务器删除，此操作不可撤销。" : "移入回收站？可在「回收站」中恢复。")) return;
    const send = override => api("/messages/batch", {
      method: "POST", body: { ids: [id], action: "delete", server, confirmed: true, override_protection: override },
    });
    try {
      try {
        await send(false);
      } catch (e) {
        if (!(e.status === 403 && e.protected)) throw e;
        if (!confirm(`这封邮件受保护：${e.message.replace(/^操作被安全策略拦截：/, "")}\n\n仍要删除这一封吗？`)) return;
        await send(true);
      }
      toast(server ? "已永久删除" : "已移入回收站"); closeDrawer();
      if (!$("#view-inbox").classList.contains("hidden")) loadMails();
      if (!$("#view-safety").classList.contains("hidden")) renderSafety();
    } catch (e) { toast(e.message, true); }
  };
  $("#d-del").addEventListener("click", () => del(false));
  $("#d-del-server").addEventListener("click", () => del(true));
}

/* ---------- 验证码看板 ---------- */

async function renderOtp() {
  const el = $("#view-otp");
  const load = async () => {
    let list;
    try { list = await api("/otp"); } catch (e) { return; }
    el.innerHTML = `
      <h2>验证码看板 <small style="color:var(--muted);font-size:12px">15 秒自动刷新 · 点码即复制</small></h2>
      ${list.length ? `<div class="grid otp-grid">${list.map(o => {
        const hot = Date.now() / 1000 - o.date_ts < 300;
        const risky = o.risk_level === "high" || o.risk_level === "medium";
        return `<div class="card otp-card ${hot && !risky ? "hot" : ""}">
          <div class="meta" style="color:${esc(o.account_color)}">● ${esc(o.account_name)}${risky ? ' <span class="badge risk-high">风险</span>' : ""}</div>
          <div class="code" data-otp="${esc(o.otp_code)}" title="点击复制">${esc(o.otp_code)}</div>
          <div class="meta" title="${esc(o.sender_addr)}">${esc(o.sender_addr)}</div>
          <div class="meta" title="${esc(o.subject)}">${esc(o.subject || "")}</div>
          <div class="fresh">${ago(o.date_ts)}</div>
          <div class="otp-card-foot">
            <button class="link-btn" data-otp-copy="${esc(o.otp_code)}">复制验证码</button>
            <button class="link-btn" data-otp-open="${o.id}">查看原邮件 →</button>
          </div>
        </div>`;
      }).join("")}</div>`
      : `<div class="empty"><div class="big">⚿</div>暂无验证码邮件</div>`}`;
    $$("[data-otp], [data-otp-copy]", el).forEach(c => c.addEventListener("click", () => copyText(c.dataset.otp || c.dataset.otpCopy)));
    $$("[data-otp-open]", el).forEach(b => b.addEventListener("click", () => openMail(+b.dataset.otpOpen)));
  };
  await load();
  otpTimer = setInterval(load, 15000);
}

/* ---------- 账户 ---------- */

async function renderAccounts() {
  const el = $("#view-accounts");
  let accounts;
  try { accounts = await api("/accounts"); } catch (e) { el.innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
  el.innerHTML = `
    <h2>邮箱账户 <button class="btn primary sm" id="btn-add-acc" style="margin-left:auto">＋ 添加账户</button></h2>
    ${accounts.length ? `<div class="grid acc-grid">${accounts.map(a => {
      const st = a.sync_state || {};
      const stateCls = st.state === "error" ? "error" : st.state === "syncing" ? "syncing" : "";
      const retryNote = st.next_retry_ts && st.next_retry_ts > Date.now() / 1000
        ? `连续失败 ${st.failures} 次，自动轮询退避中（可随时手动重试）` : "";
      return `<div class="card acc-card">
        <div class="head">
          <span class="dot" style="background:${esc(a.color)}"></span>
          <div style="min-width:0"><div class="name">${esc(a.name)} <span class="state-dot ${stateCls}"></span>${st.state === "syncing" ? `<span class="state-msg">${esc(st.msg || "同步中…")}</span>` : ""}</div>
          <div class="email">${esc(a.email)} · ${esc(META.providers[a.provider]?.label || a.provider)}${a.enabled ? "" : " · <b style='color:var(--amber)'>已停用</b>"}</div></div>
        </div>
        <div class="stats">
          <span>邮件 <b>${a.total}</b></span><span>未读 <b>${a.unread}</b></span>
          <span>上次同步 <b>${a.last_sync ? ago(a.last_sync) : "从未"}</b></span>
        </div>
        ${a.last_error ? `<div class="err">⚠ ${esc(a.last_error)}${retryNote ? `<br><small>${esc(retryNote)}</small>` : ""}</div>`
          : (accountTestErrors.get(a.id) ? `<div class="err">⚠ 本次测试连接失败：${esc(accountTestErrors.get(a.id))}</div>` : "")}
        ${a.auth_type === "oauth" && a.oauth_reauth_required ? `<div class="err">⚠ 授权已失效，需要重新登录该账户</div>` : ""}
        <div class="ops">
          <button class="btn sm" data-op="sync" data-id="${a.id}" ${!a.enabled ? "disabled" : ""}>↻ 同步</button>
          <button class="btn sm" data-op="test" data-id="${a.id}">测试连接</button>
          ${a.auth_type === "oauth" ? `<button class="btn sm" data-op="reauth" data-id="${a.id}">重新授权</button>` : ""}
          <button class="btn sm" data-op="edit" data-id="${a.id}">编辑</button>
          <button class="btn sm danger" data-op="del" data-id="${a.id}">删除</button>
        </div>
      </div>`;
    }).join("")}</div>`
    : `<div class="empty"><div class="big">📮</div>还没有账户，点击右上角「添加账户」聚合你的 QQ / 163 / Gmail / Outlook 邮箱</div>`}`;
  $("#btn-add-acc").addEventListener("click", () => accountModal());
  $$("[data-op]", el).forEach(b => b.addEventListener("click", async () => {
    const id = +b.dataset.id, op = b.dataset.op;
    if (op === "sync") {
      accountTestErrors.delete(id);
      await api(`/accounts/${id}/sync`, { method: "POST" });
      toast("已触发同步，正在拉取最新状态…");
      startSyncPolling();
    }
    if (op === "test") {
      b.disabled = true; b.textContent = "测试中…";
      const r = await api(`/accounts/${id}/test`, { method: "POST" }).catch(e => ({ ok: false, msg: e.message }));
      if (r.ok) accountTestErrors.delete(id);
      else accountTestErrors.set(id, r.msg || "连接测试失败");
      toast(r.ok ? "✓ 连接正常" : r.msg, !r.ok); renderAccounts();
    }
    if (op === "edit" || op === "reauth") accountModal(accounts.find(x => x.id === id));
    if (op === "del" && confirm("删除该账户？本地已同步的邮件也会一并删除（不影响邮箱服务器）")) {
      await api(`/accounts/${id}`, { method: "DELETE" }); toast("已删除"); renderAccounts();
    }
  }));
}

const METHOD_TAGS = {
  oauth_browser: "OAuth 登录", oauth_device: "设备码登录", app_password: "授权码", password: "密码",
};

function detectAccountProvider(email, providers) {
  const domain = String(email || "").trim().toLowerCase().split("@").pop();
  if (!domain || !String(email || "").includes("@")) return "custom";
  for (const [key, provider] of Object.entries(providers || {})) {
    if ((provider.domains || []).map(x => String(x).toLowerCase()).includes(domain)) return key;
  }
  return "custom";
}

window.addEventListener("message", ev => {
  if (ev.origin !== location.origin || ev.data?.type !== "mailhub-oauth") return;
  if (ev.data.ok) {
    closeModal();
    toast("邮箱登录成功，正在同步…");
    startSyncPolling();
    if (!$("#view-accounts").classList.contains("hidden")) renderAccounts();
  } else {
    const status = $("#ac-status");
    if (status) status.innerHTML = `<div class="err">${esc(ev.data.message || "邮箱登录失败")}</div>`;
    else toast(ev.data.message || "邮箱登录失败", true);
  }
});

function settingsLink(provider) {
  const section = { gmail: "google", outlook: "microsoft" }[provider];
  return section ? `#/settings?open=${section}` : "#/settings";
}

async function accountModal(acc = null) {
  const editing = !!acc;
  let providers;
  try { providers = (await api("/oauth/providers")).providers; }
  catch (e) { toast(e.message, true); return; }
  META.providers = providers;

  const canSwitchEditCustom = editing && acc.auth_type !== "oauth";
  const detectedEditProvider = editing ? detectAccountProvider(acc.email, providers) : "";
  const editProviderKeys = canSwitchEditCustom
    ? [...new Set([acc.provider, detectedEditProvider, "custom"].filter(k => providers[k]))]
    : [acc?.provider].filter(Boolean);

  openModal(`
    <h3>${editing ? "编辑账户" : "添加邮箱账户"}</h3>
    ${editing ? "" : `<div class="account-onboard-note">输入邮箱即可自动匹配服务商和可用的登录方式。</div>`}
    <label class="field"><span>邮箱地址</span>
      <input id="ac-email" type="email" value="${esc(acc?.email || "")}" placeholder="you@example.com"
        autocomplete="email" ${editing ? "disabled" : ""}></label>
    <label class="field"><span>邮箱服务商</span>
      <select id="ac-provider" ${editing && editProviderKeys.length <= 1 ? "disabled" : ""}>
        ${editing ? "" : '<option value="auto" selected>自动识别（推荐）</option>'}
        ${(editing ? editProviderKeys.map(k => [k, providers[k]]) : Object.entries(providers)).map(([k, p]) =>
          `<option value="${esc(k)}" ${acc?.provider === k ? "selected" : ""}>${esc(p.label)}</option>`).join("")}
      </select></label>
    <div class="provider-detected" id="ac-detected"></div>
    <div id="ac-methods"></div>
    <div id="ac-method-body"></div>
    <div id="ac-status"></div>
    <details class="imap-advanced" ${editing ? "open" : ""}>
      <summary>显示名称、颜色和同步间隔</summary>
      <label class="field"><span>显示名称（可选）</span><input id="ac-name" value="${esc(acc?.name || "")}" placeholder="如：主力邮箱"></label>
      <label class="field"><span>标记颜色</span><input id="ac-color" type="color" value="${esc(acc?.color || "#1a73e8")}" style="height:36px;padding:2px"></label>
      <label class="field"><span>轮询间隔（秒）</span><input id="ac-poll" type="number" value="${acc?.poll_interval || 300}" min="60"></label>
      ${editing ? `<label class="switch"><input type="checkbox" id="ac-enabled" ${acc.enabled ? "checked" : ""}> 启用该账户</label>` : ""}
    </details>
    <div class="ops">
      <button class="btn" id="ac-cancel">${editing ? "取消" : "关闭"}</button>
      ${editing ? '<button class="btn primary" id="ac-save">保存</button>' : ""}
    </div>`);

  let current = { provider: "", method: "" };
  const providerKey = () => {
    const sel = $("#ac-provider");
    if (editing) return sel && !sel.disabled ? sel.value : acc.provider;
    const choice = sel.value;
    return choice === "auto" ? detectAccountProvider($("#ac-email").value, providers) : choice;
  };
  const readImapPort = (inputEl, fallback = 993) => {
    if (!inputEl) return fallback;
    const raw = inputEl.value.trim();
    if (raw === "") return fallback;
    const num = Number(raw);
    return Number.isInteger(num) && num >= 1 && num <= 65535 ? num : NaN;
  };
  const commonFields = () => ({
    name: $("#ac-name").value.trim(),
    color: $("#ac-color").value || "#1a73e8",
    poll_interval: Math.max(60, +$("#ac-poll").value || 300),
  });
  const oauthPayload = () => ({
    provider: providerKey(), email: (editing ? acc.email : $("#ac-email").value).trim(),
    account_id: editing ? acc.id : 0, ...commonFields(),
  });
  const setStatus = html => { $("#ac-status").innerHTML = html; };

  const renderMethodBody = (p, method) => {
    const body = $("#ac-method-body");
    setStatus("");
    if (!method) {
      body.innerHTML = `<div class="err">${esc(p.unavailable || "当前没有可用的登录方式")}</div>
        ${p.oauth_hint ? `<div class="provider-help oauth-hint" style="margin-top:10px">${esc(p.oauth_hint)}
          <a href="${settingsLink(providerKey())}" id="ac-goto-settings">去设置</a></div>` : ""}`;
      $("#ac-goto-settings")?.addEventListener("click", closeModal);
      return;
    }
    if (method.type === "oauth_browser") {
      body.innerHTML = `
        <div class="provider-help">将在新窗口打开服务商的登录页面，授权后自动完成${editing ? "重新授权" : "添加"}，MailHub 不会接触你的登录密码。</div>
        <div class="ops" style="justify-content:flex-start;margin:0 0 12px"><button class="btn primary" id="ac-oauth">${esc(method.label)}</button></div>`;
      $("#ac-oauth").addEventListener("click", () => startBrowserOAuth(oauthPayload()));
      return;
    }
    if (method.type === "oauth_device") {
      body.innerHTML = `
        <div class="provider-help">获取一个设备码，在 Microsoft 登录页输入并确认后自动完成${editing ? "重新授权" : "添加"}。</div>
        <div class="ops" style="justify-content:flex-start;margin:0 0 12px"><button class="btn primary" id="ac-device-start">获取设备码</button></div>
        <div id="ac-device"></div>`;
      $("#ac-device-start").addEventListener("click", () => startDeviceOAuth(oauthPayload()));
      return;
    }
    const isOAuthAccount = editing && acc.auth_type === "oauth";
    const steps = (method.steps || []).map(s => `<li>${esc(s)}</li>`).join("");
    const links = (method.links || []).filter(l => /^https:\/\//i.test(l.url || ""));
    const linkHtml = links.map((l, i) =>
      `<a href="${esc(l.url)}" target="_blank" rel="noopener">${links.length > 1 ? `${i + 1}. ` : ""}${esc(l.label)} ↗</a>`).join("");
    body.innerHTML = `
      ${p.oauth_hint ? `<div class="provider-help oauth-hint">${esc(p.oauth_hint)}
        <a href="${settingsLink(providerKey())}" id="ac-goto-settings">去设置</a></div>` : ""}
      ${steps || linkHtml ? `<div class="provider-help">
        ${steps ? `<ol class="auth-steps">${steps}</ol>` : ""}
        ${linkHtml ? `<div class="auth-links">${linkHtml}</div>` : ""}
        ${method.troubleshoot ? `<div class="auth-trouble">${esc(method.troubleshoot)}</div>` : ""}
      </div>` : ""}
      ${providerKey() === "custom" ? `
        <label class="field"><span>IMAP 服务器（SSL）</span><input id="ac-host" value="${esc(acc?.imap_host || "")}" placeholder="imap.example.com"></label>
        <label class="field"><span>端口</span><input id="ac-port" type="number" value="${acc?.imap_port || 993}" min="1" max="65535"></label>` : ""}
      <label class="field"><span>${esc(method.input_label || "密码")}${editing && !isOAuthAccount ? "（留空则不修改）" : ""}</span>
        <input id="ac-secret" type="password" autocomplete="new-password" placeholder="不会在页面中回显"></label>
      ${isOAuthAccount ? `<div class="provider-help">保存后该账户将从 OAuth 改为用${esc(method.input_label)}登录。</div>` : ""}
      ${editing ? "" : `<div class="ops" style="justify-content:flex-start;margin:0 0 12px"><button class="btn primary" id="ac-add">测试连接并添加</button></div>`}`;
    $("#ac-add")?.addEventListener("click", addSecretAccount);
    $("#ac-goto-settings")?.addEventListener("click", closeModal);
  };

  const paint = (force = false) => {
    const key = providerKey();
    const p = providers[key] || providers.custom;
    const hasAddress = editing || $("#ac-email").value.includes("@");
    const automatic = !editing && $("#ac-provider").value === "auto";
    $("#ac-detected").innerHTML = !hasAddress && automatic
      ? "填写邮箱地址后自动识别"
      : `${automatic ? '<span class="ok">✓ 已自动识别</span> ' : ""}${esc(p.label)}`
        + (p.note ? `<div class="provider-note">${esc(p.note)}</div>` : "");
    if (!hasAddress && automatic) {
      $("#ac-methods").innerHTML = ""; $("#ac-method-body").innerHTML = "";
      current = { provider: "", method: "" };
      return;
    }
    const methods = p.methods || [];
    let chosen = current.provider === key ? current.method : "";
    if (!methods.some(m => m.type === chosen)) {
      const preferOAuth = !editing || acc.auth_type === "oauth";
      const match = methods.find(m => m.type.startsWith("oauth") === preferOAuth);
      chosen = (match || methods[0] || {}).type || "";
    }
    if (!force && current.provider === key && current.method === chosen) return;
    current = { provider: key, method: chosen };
    $("#ac-methods").innerHTML = methods.length > 1
      ? `<div class="chips auth-methods">${methods.map(m =>
          `<button class="chip ${m.type === chosen ? "active" : ""}" data-method="${esc(m.type)}">${esc(METHOD_TAGS[m.type] || m.label)}</button>`).join("")}</div>`
      : "";
    $$("[data-method]", $("#ac-methods")).forEach(b => b.addEventListener("click", () => {
      current.method = b.dataset.method;
      paint(true);
    }));
    renderMethodBody(p, methods.find(m => m.type === chosen));
  };

  async function addSecretAccount(ev) {
    const email = $("#ac-email").value.trim();
    if (!email.includes("@")) { setStatus('<div class="err">请填写完整邮箱地址</div>'); return; }
    const port = readImapPort($("#ac-port"), 993);
    if (Number.isNaN(port)) { setStatus('<div class="err">IMAP 端口超出范围，请填写 1-65535 之间的端口</div>'); return; }
    const body = {
      provider: providerKey(), email, ...commonFields(),
      secret: $("#ac-secret").value,
      imap_host: $("#ac-host")?.value.trim() || "",
      imap_port: port,
    };
    if (body.provider === "custom" && !body.imap_host) { setStatus('<div class="err">请填写 IMAP 服务器地址</div>'); return; }
    if (!body.secret) { setStatus('<div class="err">请填写授权码或密码</div>'); return; }
    ev.target.disabled = true; ev.target.textContent = "正在测试连接…";
    try {
      await api("/accounts", { method: "POST", body });
      closeModal(); toast("连接成功，账户已添加并开始同步"); startSyncPolling(); renderAccounts();
    } catch (e) {
      setStatus(`<div class="err">${esc(e.message)}</div>`);
      ev.target.disabled = false; ev.target.textContent = "测试连接并添加";
    }
  }

  paint(true);
  if (!editing) {
    $("#ac-email").addEventListener("input", () => { if ($("#ac-provider").value === "auto") paint(); });
  }
  if (!$("#ac-provider").disabled) {
    $("#ac-provider").addEventListener("change", () => paint(true));
  }
  $("#ac-cancel").addEventListener("click", closeModal);
  $("#ac-save")?.addEventListener("click", async ev => {
    const chosenProvider = providerKey();
    const isCustom = chosenProvider === "custom";
    const port = isCustom ? readImapPort($("#ac-port"), acc.imap_port || 993) : (providers[chosenProvider]?.port || acc.imap_port || 993);
    if (Number.isNaN(port)) { setStatus('<div class="err">IMAP 端口超出范围，请填写 1-65535 之间的端口</div>'); return; }
    const host = isCustom ? ($("#ac-host")?.value.trim() || "") : (providers[chosenProvider]?.host || acc.imap_host);
    if (isCustom && !host) { setStatus('<div class="err">请填写 IMAP 服务器地址</div>'); return; }
    const body = {
      provider: chosenProvider, email: acc.email, ...commonFields(),
      secret: $("#ac-secret")?.value || "",
      imap_host: host,
      imap_port: port,
      enabled: $("#ac-enabled").checked,
    };
    const changedLogin = body.provider !== acc.provider || body.imap_host !== acc.imap_host || body.imap_port !== acc.imap_port;
    if (changedLogin && !body.secret) {
      setStatus('<div class="err">修改邮箱服务商或 IMAP 服务器信息时必须重新填写凭据</div>');
      return;
    }
    ev.target.disabled = true; ev.target.textContent = body.secret ? "正在测试连接…" : "保存中…";
    try {
      await api(`/accounts/${acc.id}`, { method: "PUT", body });
      closeModal(); toast("已保存"); renderAccounts();
    } catch (e) {
      setStatus(`<div class="err">${esc(e.message)}</div>`);
      ev.target.disabled = false; ev.target.textContent = "保存";
    }
  });
}

async function startBrowserOAuth(payload) {
  if (!payload.email.includes("@")) { toast("请填写完整邮箱地址", true); return; }
  const popup = window.open("about:blank", "mailhub-oauth", "popup=yes,width=560,height=720");
  const status = $("#ac-status");
  try {
    const r = await api("/oauth/start", { method: "POST", body: payload });
    if (popup) {
      popup.location.replace(r.authorization_url);
      if (status) status.innerHTML = '<div class="provider-help">请在弹出的窗口完成登录，完成后这里会自动关闭。</div>';
    } else if (status) {
      status.innerHTML = `<div class="provider-help">浏览器拦截了弹窗，<a href="${esc(r.authorization_url)}" target="_blank" rel="noopener">点此继续登录</a></div>`;
    }
  } catch (e) {
    popup?.close();
    if (status) status.innerHTML = `<div class="err">${esc(e.message)}</div>`;
    else toast(e.message, true);
  }
}

async function startDeviceOAuth(payload) {
  if (!payload.email.includes("@")) { toast("请填写完整邮箱地址", true); return; }
  const box = $("#ac-device");
  let dc;
  try { dc = await api("/oauth/outlook/device/start", { method: "POST", body: payload }); }
  catch (e) { $("#ac-status").innerHTML = `<div class="err">${esc(e.message)}</div>`; return; }
  const url = dc.verification_uri_complete || dc.verification_uri;
  box.innerHTML = `
    <p style="font-size:13px">1. 打开 <a href="${esc(url)}" target="_blank" rel="noopener">${esc(dc.verification_uri)}</a></p>
    <p style="font-size:13px">2. 输入下方代码，并用 <b>${esc(payload.email)}</b> 登录：</p>
    <div class="device-code" title="点击复制">${esc(dc.user_code)}</div>
    <p id="ac-device-state" style="color:var(--muted);font-size:12px">等待授权中…（完成后自动关闭）</p>`;
  $(".device-code", box).addEventListener("click", () => copyText(dc.user_code));
  const startBtn = $("#ac-device-start");
  if (startBtn) startBtn.disabled = true;
  const deadline = Date.now() + (dc.expires_in || 900) * 1000;
  let interval = dc.interval || 5;
  const poll = async () => {
    const state = $("#ac-device-state");
    if (!state) return;
    if (Date.now() > deadline) {
      state.textContent = "设备码已过期，请重新获取";
      if (startBtn) startBtn.disabled = false;
      return;
    }
    try {
      const r = await api("/oauth/outlook/device/poll", { method: "POST", body: { transaction_id: dc.transaction_id } });
      if (r.pending) { interval = r.interval || interval; setTimeout(poll, interval * 1000); return; }
      closeModal(); toast("授权成功，正在同步…"); startSyncPolling(); renderAccounts();
    } catch (e) {
      state.textContent = "授权失败：" + e.message;
      if (startBtn) startBtn.disabled = false;
    }
  };
  setTimeout(poll, interval * 1000);
}

/* ---------- 安全中心：风险观察 / 回收站 / 审计与撤销 / 已登录设备 / 治理轨迹 ---------- */

let safetyTab = "risk";

async function renderSafety() {
  const el = $("#view-safety");
  const tabs = [
    ["risk", "风险观察"], ["trash", "回收站"], ["audit", "审计与撤销"],
    ["sessions", "已登录设备"], ["runs", "治理轨迹"],
  ];
  el.innerHTML = `
    <h2>安全中心</h2>
    <div class="toolbar"><div class="chips">
      ${tabs.map(([k, label]) =>
        `<button class="chip ${safetyTab === k ? "active" : ""}" data-tab="${k}">${label}</button>`).join("")}
    </div></div>
    <div id="safety-body"><div class="empty">加载中…</div></div>`;
  $$("[data-tab]", el).forEach(b => b.addEventListener("click", () => {
    safetyTab = b.dataset.tab; renderSafety();
  }));
  const box = $("#safety-body");
  try {
    if (safetyTab === "risk") await paintRisk(box);
    else if (safetyTab === "trash") await paintTrash(box);
    else if (safetyTab === "audit") await paintAudit(box);
    else if (safetyTab === "sessions") await paintSessions(box);
    else await paintGovernanceRuns(box);
  } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
}

async function paintRisk(box) {
  const list = await api("/review");
  if (!list.length) {
    box.innerHTML = `<div class="empty"><div class="big">✓</div>没有被自动标记的风险邮件</div>`;
    return;
  }
  const safeCats = (META.categories || []).filter(c => c !== "可疑");
  box.innerHTML = `<div class="risk-observe-note">这些邮件已由门下省自动裁决为“可疑”。真实发件地址已优先展示，绝不会自动打开链接或附件；如确认误报，可手动修正分类。</div>
    <div class="toolbar sel-bar">
      ${selAllHtml()}
      <span class="sel-info" id="risk-info"></span>
      <button class="btn sm" data-risk="read">标为已读</button>
      <button class="btn sm danger" data-risk="delete">移入回收站</button>
    </div>
    <div class="mail-list">${list.map(m => `
    <div class="card review-card">
      <div class="head">
        <input type="checkbox" class="m-check sel-row" data-id="${m.id}" aria-label="选择这封邮件">
        <span class="badge cat-${esc(m.category)}">${esc(m.category)}</span>
        ${m.risk_level && m.risk_level !== "none" ? `<span class="badge risk-${esc(m.risk_level)}">风险 ${esc(m.risk_level)}</span>` : ""}
        ${m.confidence ? `<span class="conf">置信度 ${(m.confidence * 100).toFixed(0)}%</span>` : ""}
        ${m.governance_ministry ? `<span class="conf">主责 ${esc(m.governance_ministry)}</span>` : ""}
        <span style="flex:1"></span>
        <span class="m-time">${fmtTime(m.date_ts)}</span>
      </div>
      <div class="subj" data-open="${m.id}">${esc(m.subject || "(无主题)")}</div>
      <div class="meta"><strong>${esc(m.sender_addr)}</strong>${m.sender_name ? `（显示名：${esc(m.sender_name)}）` : ""} · ${esc(m.account_name)}</div>
      ${m.governance_reason || m.ai_reason ? `<div class="why">自动裁决：${esc(m.governance_reason || m.ai_reason)}</div>` : ""}
      ${m.risk_reasons ? `<div class="why risk">⚠ ${esc(m.risk_reasons)}</div>` : ""}
      <div class="ops">
        <button class="btn sm" data-open="${m.id}">查看全文</button>
        <select class="risk-fix-cat" data-fix-sel="${m.id}" aria-label="误报修正分类">${safeCats.map(c =>
          `<option value="${esc(c)}" ${c === "通知" ? "selected" : ""}>误报 → 改为「${esc(c)}」</option>`).join("")}</select>
        <button class="btn sm" data-risk-clear="${m.id}">确认为正常</button>
      </div>
    </div>`).join("")}</div>`;
  $$("[data-open]", box).forEach(b => b.addEventListener("click", () => openMail(+b.dataset.open)));
  $$("[data-risk-clear]", box).forEach(b => b.addEventListener("click", async () => {
    const id = +b.dataset.riskClear;
    const target = $(`[data-fix-sel="${id}"]`, box)?.value || "通知";
    try {
      await api(`/messages/${id}/category`, { method: "POST", body: { category: target, clear_risk: true } });
      toast(`已确认正常并归类为「${target}」（可在审计中撤销）`);
      renderSafety(); refreshBadge();
    } catch (e) { toast(e.message, true); }
  }));
  const selected = bindSelection(box, (sel, count) => {
    $("#risk-info").innerHTML = sel.size ? `已选 <b>${sel.size}</b> / ${count} 封` : `<span class="faint">共 ${count} 封</span>`;
    $$("[data-risk]", box).forEach(b => { b.disabled = !sel.size; });
  });
  $$("[data-risk]", box).forEach(b => b.addEventListener("click", async () => {
    const ids = [...selected];
    const action = b.dataset.risk;
    if (action === "delete" && !confirm(`把选中的 ${ids.length} 封可疑邮件移入回收站？（可恢复）`)) return;
    try {
      const r = await batchInChunks(ids, { action, server: false, confirmed: true });
      toast(`已处理 ${r.count} 封` + (r.blocked.length ? `，${r.blocked.length} 封被安全策略保护` : ""));
      renderSafety(); refreshBadge();
    } catch (e) { toast(e.message, true); }
  }));
}

async function paintTrash(box) {
  const list = await api("/trash");
  if (!list.length) {
    box.innerHTML = `<div class="empty"><div class="big">🗑</div>回收站是空的</div>`;
    return;
  }
  box.innerHTML = `
    <div class="toolbar sel-bar">
      ${selAllHtml()}
      <span class="sel-info" id="trash-info"></span>
      <button class="btn sm" id="restore-selected">恢复所选</button>
      <button class="btn sm" id="restore-all">全部恢复</button>
    </div>
    <div class="sel-note">回收站中的邮件仍保留在邮箱服务器上，恢复不会丢失任何内容</div>
    <div class="mail-list">${list.map(m => `
      <div class="mail-row static">
        <input type="checkbox" class="m-check sel-row" data-id="${m.id}" aria-label="选择这封邮件">
        <span class="acc-dot" style="background:${esc(m.account_color || "#1a73e8")}"></span>
        <span class="m-sender">${esc(m.sender_addr)}</span>
        <span class="m-main">${catBadge(m)}<span class="m-subject">${esc(m.subject || "(无主题)")}</span></span>
        <span class="m-time">${ago(m.deleted_ts)}删除</span>
        <button class="btn sm" data-restore="${m.id}">恢复</button>
      </div>`).join("")}</div>`;
  const restore = async ids => {
    await api("/trash/restore", { method: "POST", body: { ids } });
    toast(`已恢复 ${ids.length} 封`); renderSafety(); refreshBadge();
  };
  const selected = bindSelection(box, (sel, count) => {
    $("#trash-info").innerHTML = sel.size ? `已选 <b>${sel.size}</b> / ${count} 封` : `<span class="faint">共 ${count} 封</span>`;
    $("#restore-selected").disabled = !sel.size;
  });
  $("#restore-selected").addEventListener("click", () => restore([...selected]));
  $("#restore-all").addEventListener("click", () => restore(list.map(m => m.id)));
  $$("[data-restore]", box).forEach(b => b.addEventListener("click", () => restore([+b.dataset.restore])));
}

function formatAuditReason(reason) {
  return String(reason || "").replace(/[（(]([a-z_]+)[）)]/g, (m, code) =>
    ACTION_LABELS[code] ? `（${ACTION_LABELS[code]}）` : m);
}

async function paintAudit(box) {
  const params = new URLSearchParams({
    limit: auditState.limit, offset: auditState.offset,
    action: auditState.action, allowed: auditState.allowed,
  });
  const d = await api("/audit?" + params);
  const filterBar = `
    <div class="toolbar">
      <select id="au-action" aria-label="按动作筛选">
        <option value="">全部动作</option>
        ${Object.entries(ACTION_LABELS).map(([k, lbl]) =>
          `<option value="${esc(k)}" ${auditState.action === k ? "selected" : ""}>${esc(lbl)}</option>`).join("")}
      </select>
      <select id="au-allowed" aria-label="按放行状态筛选">
        <option value="-1">全部结果</option>
        <option value="1" ${auditState.allowed === 1 ? "selected" : ""}>已放行</option>
        <option value="0" ${auditState.allowed === 0 ? "selected" : ""}>被策略拦截</option>
      </select>
      <div class="spacer"></div>
      <span class="faint" style="font-size:12.5px">共 ${d.total} 条审计记录</span>
    </div>`;
  const page = Math.floor(auditState.offset / auditState.limit) + 1;
  const pages = Math.max(1, Math.ceil(d.total / auditState.limit));
  box.innerHTML = filterBar + (d.items.length ? `
    <div class="audit-list">${d.items.map(a => `
      <div class="audit-row ${a.allowed ? "" : "blocked"}">
        <span class="tier tier-${esc(a.tier || "?")}" title="安全分级 ${esc(a.tier || "?")}">${esc(a.tier || "?")}</span>
        <span class="act">${esc(ACTION_LABELS[a.action] || a.action)}</span>
        <span class="who">${esc(ACTOR_LABELS[a.actor] || a.actor)}</span>
        <span class="cnt">${a.target_count} 封</span>
        <span class="why">${a.allowed ? "" : "已拦截 · "}${esc(formatAuditReason(a.reason))}</span>
        <span class="m-time" title="${esc(fmtDateTime(a.ts))}">${fmtTime(a.ts)}</span>
        ${a.reversible && !a.undone
          ? `<button class="btn sm" data-undo="${a.id}">撤销</button>`
          : `<span class="undone">${a.undone ? "已撤销" : (a.allowed ? "不可撤销" : "已拦截")}</span>`}
      </div>`).join("")}</div>
    <div class="pager">
      <button class="btn sm" id="au-prev" ${auditState.offset <= 0 ? "disabled" : ""}>‹ 上一页</button>
      <span>${page} / ${pages}</span>
      <button class="btn sm" id="au-next" ${auditState.offset + auditState.limit >= d.total ? "disabled" : ""}>下一页 ›</button>
    </div>` : `<div class="empty">没有匹配的审计记录</div>`);

  $("#au-action").addEventListener("change", ev => { auditState.action = ev.target.value; auditState.offset = 0; paintAudit(box); });
  $("#au-allowed").addEventListener("change", ev => { auditState.allowed = +ev.target.value; auditState.offset = 0; paintAudit(box); });
  $("#au-prev")?.addEventListener("click", () => { auditState.offset = Math.max(0, auditState.offset - auditState.limit); paintAudit(box); });
  $("#au-next")?.addEventListener("click", () => { auditState.offset += auditState.limit; paintAudit(box); });
  $$("[data-undo]", box).forEach(b => b.addEventListener("click", async () => {
    try {
      const r = await api(`/audit/${b.dataset.undo}/undo`, { method: "POST" });
      toast(`已撤销，恢复 ${r.restored} 封` + (r.rule_note ? `（${r.rule_note}）` : ""));
      paintAudit(box); refreshBadge();
    } catch (e) { toast(e.message, true); }
  }));
}

async function paintSessions(box) {
  const data = await api("/sessions");
  const items = data.items || [];
  box.innerHTML = `
    <div class="toolbar">
      <span class="faint" style="font-size:12.5px">共 ${items.length} 台已登录设备；会话凭证仅以 SHA-256 保存在服务端，可随时单台吊销。</span>
      <div class="spacer"></div>
      <button class="btn sm danger" id="sess-revoke-all">退出所有其他设备</button>
    </div>
    ${items.length ? items.map(s => `
      <div class="session-row">
        <div class="s-main">
          <div class="s-title">
            <span>${esc(s.label || (s.client === "android" ? "Android 客户端" : "网页浏览器"))}</span>
            <span class="badge ${s.client === "android" ? "cat-订阅" : "cat-通知"}">${s.client === "android" ? "Android" : "Web"}</span>
            ${s.current ? `<span class="badge cat-重要">当前设备</span>` : ""}
          </div>
          <div class="s-meta">会话 ID: <code>${esc(s.id)}</code> · 登录于 ${esc(fmtDateTime(s.created_ts))} · 最近活跃 ${ago(s.last_seen_ts || s.created_ts)} · 有效期至 ${esc(fmtDateTime(s.expires_ts))}</div>
        </div>
        ${s.current ? `<span class="faint" style="font-size:12px">当前会话</span>`
          : `<button class="btn sm danger" data-sess-del="${esc(s.id)}">吊销</button>`}
      </div>`).join("") : `<div class="empty">暂无活跃会话</div>`}`;

  $("#sess-revoke-all").addEventListener("click", async () => {
    if (!confirm("所有其他设备上的登录都将失效，确认？")) return;
    try {
      const r = await api("/sessions/revoke-all", { method: "POST" });
      toast(`已吊销 ${r.revoked} 个会话，当前设备保持登录`);
      paintSessions(box);
    } catch (e) { toast(e.message, true); }
  });
  $$("[data-sess-del]", box).forEach(b => b.addEventListener("click", async () => {
    if (!confirm("吊销该设备的登录会话？")) return;
    try {
      await api(`/sessions/${encodeURIComponent(b.dataset.sessDel)}`, { method: "DELETE" });
      toast("已吊销该设备会话");
      paintSessions(box);
    } catch (e) { toast(e.message, true); }
  }));
}

const TRIGGER_LABELS = {
  "user-one-click": "手动一键分拣", "user-resort": "手动重分拣", sync: "同步自动触发",
  system: "系统调度", demo: "演示初始化", "legacy-ai-button": "一键分拣",
};
async function paintGovernanceRuns(box) {
  const data = await api("/governance/runs?limit=20");
  const items = data.items || [];
  if (!items.length) {
    box.innerHTML = `<div class="empty">还没有三省六部自动治理运行记录</div>`;
    return;
  }
  box.innerHTML = items.map(run => {
    const stCls = run.status === "completed" ? "cat-订阅" : run.status === "failed" ? "cat-可疑" : "cat-验证码";
    const stText = run.status === "completed" ? "已完成" : run.status === "failed" ? "失败" : "运行中";
    return `<div class="run-card">
      <div class="run-head">
        <strong>#${run.id}</strong>
        <span class="badge ${stCls}">${stText}</span>
        <span class="badge cat-未分类">${esc(TRIGGER_LABELS[run.trigger] || run.trigger)}</span>
        <span class="faint">${esc(run.version)}</span>
        <span style="margin-left:auto" class="faint">${esc(fmtDateTime(run.started_ts))}${run.duration_sec ? `（耗时 ${run.duration_sec}s）` : ""}</span>
      </div>
      <div class="run-metrics">
        <span>选中 <b>${run.selected_count}</b></span>
        <span>处理 <b>${run.processed_count}</b></span>
        <span>AI 判定 <b>${run.ai_count}</b></span>
        <span>规则回退 <b>${run.fallback_count}</b></span>
        <span>标记可疑 <b>${run.suspicious_count}</b></span>
      </div>
      <div class="ministry-strip">
        ${MINISTRY_ORDER.map(m => `<span><b>${m}</b> ${(run.ministry_counts || {})[m] || 0}</span>`).join("")}
      </div>
      ${run.error ? `<div class="governance-error">${esc(run.error)}</div>` : ""}
    </div>`;
  }).join("");
}

/* ---------- 设置（含可视化规则编辑器、规则模拟器、未保存提醒） ---------- */

const SETTINGS_OPEN_KEY = "mailhub.settings.open";
let settingsOpen = null;
function loadSettingsOpen() {
  if (settingsOpen) return settingsOpen;
  try { settingsOpen = new Set(JSON.parse(localStorage.getItem(SETTINGS_OPEN_KEY) || "[]")); }
  catch (e) { settingsOpen = new Set(); }
  return settingsOpen;
}
function saveSettingsOpen() {
  try { localStorage.setItem(SETTINGS_OPEN_KEY, JSON.stringify([...settingsOpen])); } catch (e) {}
}

function inferRuleEditState(pattern) {
  const raw = String(pattern || "");
  if (!raw) return { mode: "contains", text: "" };
  let out = "";
  for (let i = 0; i < raw.length; i++) {
    const ch = raw[i];
    if (ch === "\\") {
      if (i + 1 >= raw.length) return { mode: "regex", text: raw };
      const next = raw[i + 1];
      if (/[a-zA-Z0-9]/.test(next)) return { mode: "regex", text: raw };
      out += next;
      i++;
    } else if ("()[]{}?*+-|^$.".includes(ch)) {
      return { mode: "regex", text: raw };
    } else {
      out += ch;
    }
  }
  return { mode: "contains", text: out };
}

function renderRulesSectionHtml(rules) {
  const editing = rules.find(r => r.id === ruleEditId) || null;
  const editState = editing ? inferRuleEditState(editing.pattern) : { mode: "contains", text: "" };
  return `
    <div class="provider-help" style="margin-bottom:10px">
      自定义规则优先级高于内置规则（数字越小越先匹配）。不确定写法是否正确？先点「预览命中」查看会匹配当前收件箱里的哪些邮件，确认无误再保存。
    </div>
    <div id="rule-list">${rules.length ? rules.map(r => `
      <div class="rule-row ${r.enabled ? "" : "disabled"}">
        <label class="switch" title="启用或暂停此规则"><input type="checkbox" data-rule-toggle="${r.id}" ${r.enabled ? "checked" : ""}></label>
        <span class="rule-prio">P${r.priority}</span>
        <span class="badge cat-${esc(r.category)}">${esc(r.category)}</span>
        ${r.name ? `<span class="rule-name">${esc(r.name)}</span>` : ""}
        <span class="faint">${esc(FIELD_LABELS[r.field] || r.field)}</span>
        <code>${esc(r.pattern)}</code>
        <span style="flex:1"></span>
        <button class="btn sm" data-rule-edit="${r.id}">编辑</button>
        <button class="btn sm danger" data-rule-del="${r.id}" title="删除规则">✕</button>
      </div>`).join("") : `<div style="color:var(--muted);font-size:12.5px;padding:6px 0">暂无自定义规则</div>`}
    </div>
    <div class="rule-editor">
      <div style="font-weight:600;font-size:13px;margin-bottom:8px">${editing ? `编辑规则 #${editing.id}` : "新建分类规则"}</div>
      <div class="rule-editor-grid">
        <input id="r-name" placeholder="规则名称（可选，如 GitHub 通知）" value="${esc(editing?.name || "")}">
        <select id="r-field" aria-label="匹配字段">
          <option value="sender" ${(!editing || editing.field === "sender") ? "selected" : ""}>发件人</option>
          <option value="subject" ${editing?.field === "subject" ? "selected" : ""}>主题</option>
          <option value="body" ${editing?.field === "body" ? "selected" : ""}>正文</option>
        </select>
        <select id="r-mode" aria-label="匹配方式">
          <option value="contains" ${editState.mode === "contains" ? "selected" : ""}>包含关键词（自动转义）</option>
          <option value="regex" ${editState.mode === "regex" ? "selected" : ""}>正则表达式</option>
        </select>
        <select id="r-cat" aria-label="目标分类">${(META.categories || []).map(c =>
          `<option value="${esc(c)}" ${editing?.category === c ? "selected" : ""}>${esc(c)}</option>`).join("")}</select>
        <input id="r-prio" type="number" min="1" max="10000" value="${editing?.priority ?? 100}" title="优先级（数字越小越优先）" placeholder="优先级">
      </div>
      <div class="rule-editor-ops">
        <input id="r-pattern" placeholder="关键词或正则，如 @github.com 或 发票|报销" value="${esc(editState.text)}" style="flex:1;min-width:200px">
        <button class="btn sm" id="r-preview">预览命中</button>
        <button class="btn sm primary" id="r-add">${editing ? "保存修改" : "添加规则"}</button>
        ${editing ? `<button class="btn sm" id="r-cancel-edit">取消编辑</button>` : ""}
      </div>
      <div id="r-preview-out"></div>
    </div>
    <div style="display:flex;justify-content:flex-end;margin-top:10px">
      <button class="btn sm" id="r-apply-all" ${rules.length ? "" : "disabled"}>立即将启用规则应用到现有邮件</button>
    </div>`;
}

async function renderSettings() {
  settingsDirty = false;
  const el = $("#view-settings");
  let s, rules;
  try { [s, rules] = await Promise.all([api("/settings"), api("/rules")]); }
  catch (e) { el.innerHTML = `<div class="empty">${esc(e.message)}</div>`; return; }
  const opened = loadSettingsOpen();
  const focus = new URLSearchParams(location.hash.split("?")[1] || "").get("open") || "";
  if (focus) { opened.add(focus); saveSettingsOpen(); }
  const secOpen = key => (opened.has(key) ? "open" : "");
  const channelCount = [s.notify_bark_set, s.notify_tg_token_set && s.notify_tg_chat, s.notify_onepush_set].filter(Boolean).length;
  const secStatus = {
    ai: s.ai_enabled ? `已启用 · ${s.ai_model || "未选模型"}` : "未启用",
    bill: `金额阈值 ¥${s.bill_amount_threshold}`,
    google: s.google_oauth_configured ? "已启用" : "未配置",
    microsoft: s.microsoft_oauth_configured ? "已启用" : (s.microsoft_oauth_device_configured ? "仅设备码" : "未配置"),
    deploy: "",
    notify: channelCount ? `${channelCount} 个通道` : "未配置",
    clean: (s.clean_otp_days ? `验证码保留 ${s.clean_otp_days} 天` : "不自动清理") + (s.imap_idle_enabled ? " · IDLE 实验已开" : ""),
    data: "手动下载",
    password: "",
    rules: rules.length ? `${rules.length} 条` : "暂无",
  };

  el.innerHTML = `
    <h2>设置</h2>
    <div class="set-list" id="settings-form-root">
      <details class="card set-sec" data-sec="ai" ${secOpen("ai")}>
        <summary><h3>${ico("sparkle")} AI 智能分类与摘要</h3><span class="sec-status">${esc(secStatus.ai)}</span></summary>
        <div class="sec-body">
          <div class="set-row"><div class="l">启用 AI<small>由 AI 阅读邮件内容判定分类（规则作参考和兜底），并生成每日晨报</small></div>
            <label class="switch"><input type="checkbox" id="s-ai" ${s.ai_enabled ? "checked" : ""}></label></div>
          <div class="set-row"><div class="l">接口地址<small>OpenAI 兼容 /v1（如本地 Ollama）</small></div>
            <input id="s-base" value="${esc(s.ai_base_url)}"></div>
          <div class="set-row"><div class="l">API Key<small>${s.ai_key_set ? "已设置（留空不修改）" : "未设置"}</small></div>
            <input id="s-key" type="password" placeholder="sk-…"></div>
          <div class="set-row"><div class="l">模型</div>
            <div class="set-ctl">
              <input id="s-model" value="${esc(s.ai_model)}" list="model-list"><datalist id="model-list"></datalist>
              <button class="btn sm" id="s-fetch-models" title="从接口拉取模型列表">拉取</button>
            </div></div>
          <div class="set-row"><div class="l">发送正文<small>每封最多 1500 字，验证码和密码已遮蔽、链接只保留域名；关闭后仅发送主题+发件人</small></div>
            <label class="switch"><input type="checkbox" id="s-body" ${s.ai_send_body ? "checked" : ""}></label></div>
          <div class="set-row"><div class="l">AI 判定范围<small>注入和中高风险邮件始终不发给 AI</small></div>
            <select id="s-ai-scope" style="width:auto">${[
              ["all", "全部邮件"], ["uncertain", "规则拿不准的邮件"], ["other", "仅规则未识别的邮件"],
            ].map(([v, label]) => `<option value="${v}" ${s.ai_scope === v ? "selected" : ""}>${label}</option>`).join("")}</select></div>
          <div class="set-row"><div class="l">历史邮件回溯天数<small>升级后重新治理旧邮件时，只把这些天内的交给 AI；0 = 不限</small></div>
            <input id="s-ai-backfill" type="number" min="0" max="365" value="${s.ai_backfill_days}" style="max-width:90px"></div>
          <div class="set-row"><div class="l">晨报生成时间</div>
            <select id="s-hour">${Array.from({ length: 24 }, (_, h) =>
              `<option value="${h}" ${s.digest_hour === h ? "selected" : ""}>${String(h).padStart(2, "0")}:00</option>`).join("")}</select></div>
          <div class="ops" style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
            <button class="btn sm" id="s-ai-test">测试连通</button>
            <button class="btn sm" id="s-classify-now">一键三省六部分拣</button>
          </div>
        </div>
      </details>

      <details class="card set-sec" data-sec="rules" ${secOpen("rules")}>
        <summary><h3>${ico("ruler")} 自定义分类规则与模拟器 <small>优先于内置规则</small></h3><span class="sec-status">${esc(secStatus.rules)}</span></summary>
        <div class="sec-body" id="rules-sec-body">${renderRulesSectionHtml(rules)}</div>
      </details>

      <details class="card set-sec" data-sec="bill" ${secOpen("bill")}>
        <summary><h3>${ico("ruler")} 账单分级</h3><span class="sec-status">${esc(secStatus.bill)}</span></summary>
        <div class="sec-body">
          <div class="provider-help">账单分为「重要账单」和「一般账单」：先识别交易画像，再按下方阈值定级。邮件详情里改过的等级会被记住并用于同类邮件。</div>
          <div class="set-row"><div class="l">金额阈值（元）<small>折合人民币不低于此值的账单一律重要；0 = 不按金额判断</small></div>
            <input id="s-bill-amount" type="number" min="0" step="10" value="${s.bill_amount_threshold}" style="max-width:110px"></div>
          <div class="set-row"><div class="l">例行流水阈值<small>同类账单近 30 天达到这么多封、且不是本人主动付款时视为一般；0 = 不启用</small></div>
            <input id="s-bill-routine" type="number" min="0" value="${s.bill_routine_count}" style="max-width:90px"></div>
          <div class="set-row"><div class="l">自动续费扣款</div>
            <select id="s-bill-auto" style="width:auto">${BILL_TIERS.map(t => `<option ${s.bill_auto_renew === t ? "selected" : ""}>${t}</option>`).join("")}</select></div>
          <div class="set-row"><div class="l">退款</div>
            <select id="s-bill-refund" style="width:auto">${BILL_TIERS.map(t => `<option ${s.bill_refund === t ? "selected" : ""}>${t}</option>`).join("")}</select></div>
          <div class="set-row"><div class="l">一般账单保留天数<small>0 = 不自动清理；到期每天移入回收站（带附件的不动）</small></div>
            <input id="s-bill-clean" type="number" min="0" value="${s.clean_bill_minor_days}" style="max-width:90px"></div>
        </div>
      </details>

      <details class="card set-sec" data-sec="google" ${secOpen("google")}>
        <summary><h3>${ico("key")} Google 登录导入</h3><span class="sec-status">${esc(secStatus.google)}</span></summary>
        <div class="sec-body">
          <div class="provider-help">
            OAuth + PKCE + XOAUTH2 方式，配置后无需 Gmail 应用专用密码。
            <a href="https://console.cloud.google.com/apis/credentials" target="_blank" rel="noopener">打开 Google Cloud 凭据页面 ↗</a>
            <ol class="auth-steps" style="margin-top:6px">
              <li>启用 Gmail API，OAuth 同意屏幕选「外部」，范围添加 <code>https://mail.google.com/</code></li>
              <li>创建「Web 应用」OAuth 客户端，重定向 URI 填下方回调地址</li>
              <li>将发布状态设为「正式版 / In production」（测试模式 7 天后令牌失效）</li>
            </ol>
          </div>
          ${s.google_oauth_configuration_error ? `<div class="provider-help" style="color:var(--danger)">${esc(s.google_oauth_configuration_error)}</div>` : ""}
          <div class="set-row"><div class="l">状态<small>${s.google_oauth_configured ? "已启用登录式导入" : "尚未配置完整客户端"}</small></div>
            <span class="badge ${s.google_oauth_configured ? "cat-通知" : "cat-未分类"}">${s.google_oauth_source === "environment" ? "环境变量" : (s.google_oauth_configured ? "设置页" : "未启用")}</span></div>
          <div class="set-row"><div class="l">回调地址</div>
            <div class="set-ctl"><input id="s-google-callback" value="${esc(s.google_oauth_callback_url)}" readonly class="select-on-click"><button class="btn sm" id="s-google-copy">复制</button></div></div>
          <div class="set-row"><div class="l">Client ID</div>
            <input id="s-google-id" value="${esc(s.google_oauth_client_id || "")}" ${s.google_oauth_source === "environment" ? "disabled" : ""}></div>
          <div class="set-row"><div class="l">Client Secret<small>${s.google_oauth_client_secret_set ? "已设置（留空不修改）" : "未设置"}</small></div>
            <input id="s-google-secret" type="password" placeholder="留空不修改" ${s.google_oauth_source === "environment" ? "disabled" : ""}></div>
          <div class="set-row"><div class="l">清除 Client Secret</div>
            <label class="switch"><input type="checkbox" id="s-google-clear" ${s.google_oauth_source === "environment" ? "disabled" : ""}></label></div>
        </div>
      </details>

      <details class="card set-sec" data-sec="microsoft" ${secOpen("microsoft")}>
        <summary><h3>${ico("key")} Microsoft 登录导入</h3><span class="sec-status">${esc(secStatus.microsoft)}</span></summary>
        <div class="sec-body">
          <div class="provider-help">
            在 Microsoft Entra 注册自有应用：只填 Client ID 即可启用设备码登录与自动令牌刷新；再填 Client Secret 可启用网页登录。
            <a href="https://entra.microsoft.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade" target="_blank" rel="noopener">打开 Microsoft Entra ↗</a>
          </div>
          <div class="set-row"><div class="l">网页登录<small>${s.microsoft_oauth_configured ? "已启用授权码 + PKCE" : "需要 Client ID 和 Client Secret"}</small></div>
            <span class="badge ${s.microsoft_oauth_configured ? "cat-通知" : "cat-未分类"}">${s.microsoft_oauth_configured ? "已启用" : "未启用"}</span></div>
          <div class="set-row"><div class="l">设备码登录<small>${s.microsoft_oauth_device_configured ? "使用本项目 Client ID（支持后台自动刷新）" : "需要 Client ID 并开启公共客户端流"}</small></div>
            <span class="badge ${s.microsoft_oauth_device_configured ? "cat-通知" : "cat-未分类"}">${s.microsoft_oauth_device_configured ? "已启用" : "未启用"}</span></div>
          <div class="set-row"><div class="l">回调地址</div>
            <div class="set-ctl"><input id="s-microsoft-callback" value="${esc(s.microsoft_oauth_callback_url)}" readonly class="select-on-click"><button class="btn sm" id="s-microsoft-copy">复制</button></div></div>
          <div class="set-row"><div class="l">Client ID</div>
            <input id="s-microsoft-id" value="${esc(s.microsoft_oauth_client_id || "")}" ${s.microsoft_oauth_source === "environment" ? "disabled" : ""}></div>
          <div class="set-row"><div class="l">Client Secret<small>${s.microsoft_oauth_client_secret_set ? "已设置（留空不修改）" : "网页登录尚未设置"}</small></div>
            <input id="s-microsoft-secret" type="password" placeholder="留空不修改" ${s.microsoft_oauth_source === "environment" ? "disabled" : ""}></div>
          <div class="set-row"><div class="l">清除 Client Secret<small>清除后仍保留设备码登录与令牌刷新</small></div>
            <label class="switch"><input type="checkbox" id="s-microsoft-clear" ${s.microsoft_oauth_source === "environment" ? "disabled" : ""}></label></div>
        </div>
      </details>

      <details class="card set-sec" data-sec="deploy" ${secOpen("deploy")}>
        <summary><h3>${ico("shield")} 登录通道与接入器自检</h3><span class="sec-status">${esc(secStatus.deploy)}</span></summary>
        <div class="sec-body"><div id="s-deploy"><div class="provider-help">读取中…</div></div></div>
      </details>

      <details class="card set-sec" data-sec="notify" ${secOpen("notify")}>
        <summary><h3>${ico("bell")} 通知推送</h3><span class="sec-status">${esc(secStatus.notify)}</span></summary>
        <div class="sec-body">
          <div class="set-row"><div class="l">Bark 推送地址<small>${s.notify_bark_set ? `已设置：${esc(s.notify_bark_host)}（留空不修改）` : "如 https://api.day.app/你的Key"}</small></div>
            <input id="s-bark" value="" placeholder="留空不启用"></div>
          ${s.notify_bark_set ? `<div class="set-row" style="display:block"><label style="display:flex;gap:6px;align-items:center;font-size:12px;color:var(--muted)"><input type="checkbox" id="s-bark-clear" style="width:auto"> 清除 Bark 地址</label></div>` : ""}
          <div class="set-row"><div class="l">Telegram Bot Token<small>${s.notify_tg_token_set ? "已设置（留空不修改）" : "未设置"}</small></div>
            <input id="s-tg-token" type="password" placeholder="123456:ABC…"></div>
          ${s.notify_tg_token_set ? `<div class="set-row" style="display:block"><label style="display:flex;gap:6px;align-items:center;font-size:12px;color:var(--muted)"><input type="checkbox" id="s-tg-clear" style="width:auto"> 清除 Telegram Token</label></div>` : ""}
          <div class="set-row"><div class="l">Telegram Chat ID</div>
            <input id="s-tg-chat" value="${esc(s.notify_tg_chat)}" placeholder="留空不启用"></div>
          <div class="set-row" style="display:block"><div class="l">Onepush 推送<small>${s.notify_onepush_set ? `已设置：${esc(s.notify_onepush_provider || "未知服务商")}（留空不修改）` : "未设置"}。支持 YAML 配置，保存时自动校验必填参数</small></div>
            <textarea id="s-onepush" rows="4" spellcheck="false" autocomplete="off"
              style="width:100%;margin-top:8px;font-family:var(--mono);font-size:12.5px"
              placeholder="provider: serverchanturbo&#10;sctkey: SCT16xxxxxxxxxxxx"></textarea>
            ${s.notify_onepush_set ? `<label style="display:flex;gap:6px;align-items:center;margin-top:6px;font-size:12px;color:var(--muted)"><input type="checkbox" id="s-onepush-clear" style="width:auto"> 清除已保存的 Onepush 配置</label>` : ""}</div>
          <div class="set-row"><div class="l">推送重要/安全邮件</div>
            <label class="switch"><input type="checkbox" id="s-ntf-imp" ${s.notify_important ? "checked" : ""}></label></div>
          <div class="set-row"><div class="l">推送验证码<small>验证码多时会比较吵</small></div>
            <label class="switch"><input type="checkbox" id="s-ntf-otp" ${s.notify_otp ? "checked" : ""}></label></div>
          <div style="text-align:right;margin-top:8px"><button class="btn sm" id="s-ntf-test">发送测试推送</button></div>
          <div id="s-ntf-result" style="font-size:12px;margin-top:6px;text-align:right"></div>
        </div>
      </details>

      <details class="card set-sec" data-sec="clean" ${secOpen("clean")}>
        <summary><h3>${ico("broom")} 自动清理与同步</h3><span class="sec-status">${esc(secStatus.clean)}</span></summary>
        <div class="sec-body">
          <div class="set-row"><div class="l">验证码邮件保留天数<small>0 = 不自动清理；到期每天自动删除</small></div>
            <input id="s-clean-days" type="number" min="0" value="${s.clean_otp_days}" style="max-width:90px"></div>
          <div class="set-row"><div class="l">同步删除服务器邮件<small>开启后自动清理会连同邮箱服务器一起删</small></div>
            <label class="switch"><input type="checkbox" id="s-clean-server" ${s.clean_server ? "checked" : ""}></label></div>
          <div class="set-row"><div class="l">与邮箱服务器同步已读状态（双向）<small>开启后两端已读/未读状态互通</small></div>
            <label class="switch"><input type="checkbox" id="s-sync-read" ${s.sync_read_state ? "checked" : ""}></label></div>
          <div class="set-row"><div class="l">IMAP IDLE 实时唤醒 <span class="badge cat-未分类">实验性</span><small>实验性、默认关闭、未经真实服务器长时间验证。开启后仅建立只读 EXAMINE + IDLE 连接唤醒同步（每账户最多 1 条，全局最多 6 条），不改任何服务器状态</small></div>
            <label class="switch"><input type="checkbox" id="s-imap-idle" ${s.imap_idle_enabled ? "checked" : ""}></label></div>
          <div class="set-row"><div class="l">正文保留天数<small>超期只清正文、保留标题/摘要/验证码</small></div>
            <input id="s-body-days" type="number" min="0" value="${s.body_keep_days}" style="max-width:90px"></div>
        </div>
      </details>

      <details class="card set-sec" data-sec="data" ${secOpen("data")} id="data-sec-root">
        <summary><h3>${ico("shield")} 数据备份与导出</h3><span class="sec-status">${esc(secStatus.data)}</span></summary>
        <div class="sec-body" id="data-sec-body">
          <div class="provider-help">
            SQLite 热备使用在线备份 API，WAL 模式下也能拿到一致快照。默认保留服务端加密后的邮箱凭据（<b>不含 MAILHUB_SECRET</b>），也可勾选剔除全部凭据；
            填写加密口令后将生成带版本头的 <code>MHBAK1</code>（AES-256-GCM）加密文件，可用 <code>python scripts/decrypt_backup.py -i 文件.enc</code> 离线解密。
          </div>
          <div class="set-row"><div class="l">加密口令（可选）<small>至少 8 位；留空则按原格式不加密导出。口令仅本次使用，服务端不保存</small></div>
            <input id="s-backup-pass" type="password" autocomplete="new-password" placeholder="留空则不加密（至少 8 位）"></div>
          <div class="set-row"><div class="l">热备中剔除账户与推送凭据<small>开启后在备份副本内清空邮箱密码/OAuth/AI/推送密钥并紧缩数据页</small></div>
            <label class="switch"><input type="checkbox" id="s-backup-strip-cred"></label></div>
          <div class="set-row"><div class="l">完整数据库热备<small>.sqlite3（或 .sqlite3.enc）文件，恢复后需重新登录</small></div>
            <button class="btn sm" id="s-backup-db">下载热备</button></div>
          <div class="set-row"><div class="l">审计日志（JSON）<small>机器可读，最多 5000 条/次；填写口令时走加密导出</small></div>
            <button class="btn sm" id="s-export-audit-json">导出 JSON</button></div>
          <div class="set-row"><div class="l">审计日志（CSV）<small>Excel 可直接打开，已做公式注入防护；填写口令时走加密导出</small></div>
            <button class="btn sm" id="s-export-audit-csv">导出 CSV</button></div>
          <div id="s-data-result" class="faint" style="font-size:12px;text-align:right"></div>
        </div>
      </details>

      <details class="card set-sec" data-sec="password" ${secOpen("password")}>
        <summary><h3>${ico("key")} 修改管理密码与会话</h3><span class="sec-status"></span></summary>
        <div class="sec-body">
          <div class="set-row"><div class="l">原密码</div><input id="s-old-pwd" type="password"></div>
          <div class="set-row"><div class="l">新密码<small>至少 8 位；修改后其他设备需要重新登录</small></div><input id="s-new-pwd" type="password"></div>
          <div class="set-row"><div class="l">登录会话<small>也可以前往「安全中心 → 已登录设备」逐台查看与吊销</small></div>
            <div style="display:flex;gap:8px"><a class="btn sm" href="#/safety?tab=sessions">管理设备</a><button class="btn sm danger" id="s-revoke-sessions">退出所有其他设备</button></div></div>
        </div>
      </details>
    </div>

    <div class="settings-save-bar" id="settings-save-bar">
      <span class="dirty-hint hidden" id="settings-dirty-hint">● 有未保存的设置更改</span>
      <button class="btn primary" id="s-save">保存全部设置</button>
    </div>`;

  // 监听除规则编辑器外的所有设置输入，提示有未保存修改
  const markDirty = ev => {
    if (ev.target.closest("#rules-sec-body") || ev.target.closest("#data-sec-body")) return;
    settingsDirty = true;
    $("#settings-save-bar")?.classList.add("dirty");
    $("#settings-dirty-hint")?.classList.remove("hidden");
  };
  $("#settings-form-root").addEventListener("input", markDirty);
  $("#settings-form-root").addEventListener("change", markDirty);

  // 保存全部设置
  $("#s-save").addEventListener("click", async () => {
    const body = {
      ai_enabled: $("#s-ai").checked,
      ai_base_url: $("#s-base").value.trim(),
      ai_model: $("#s-model").value.trim(),
      ai_send_body: $("#s-body").checked,
      ai_scope: $("#s-ai-scope").value,
      ai_backfill_days: +$("#s-ai-backfill").value || 0,
      clean_otp_days: +$("#s-clean-days").value || 0,
      clean_server: $("#s-clean-server").checked,
      digest_hour: +$("#s-hour").value,
      notify_tg_chat: $("#s-tg-chat").value.trim(),
      notify_important: $("#s-ntf-imp").checked,
      notify_otp: $("#s-ntf-otp").checked,
      body_keep_days: +$("#s-body-days").value || 0,
      bill_amount_threshold: Math.max(0, +$("#s-bill-amount").value || 0),
      bill_routine_count: Math.max(0, +$("#s-bill-routine").value || 0),
      bill_auto_renew: $("#s-bill-auto").value,
      bill_refund: $("#s-bill-refund").value,
      clean_bill_minor_days: Math.max(0, +$("#s-bill-clean").value || 0),
    };
    const syncRead = $("#s-sync-read");
    if (syncRead && syncRead.checked !== !!s.sync_read_state) body.sync_read_state = syncRead.checked;
    const imapIdle = $("#s-imap-idle");
    if (imapIdle && imapIdle.checked !== !!s.imap_idle_enabled) body.imap_idle_enabled = imapIdle.checked;
    const googleId = $("#s-google-id");
    if (googleId && !googleId.disabled) {
      body.google_oauth_client_id = googleId.value.trim();
      body.clear_google_oauth_client_secret = $("#s-google-clear").checked;
      const gs = $("#s-google-secret").value.trim();
      if (gs) body.google_oauth_client_secret = gs;
    }
    const microsoftId = $("#s-microsoft-id");
    if (microsoftId && !microsoftId.disabled) {
      body.microsoft_oauth_client_id = microsoftId.value.trim();
      body.clear_microsoft_oauth_client_secret = $("#s-microsoft-clear").checked;
      const ms = $("#s-microsoft-secret").value.trim();
      if (ms) body.microsoft_oauth_client_secret = ms;
    }
    const key = $("#s-key").value.trim(); if (key) body.ai_key = key;
    const barkUrl = $("#s-bark").value.trim(); if (barkUrl) body.notify_bark_url = barkUrl;
    if ($("#s-bark-clear")?.checked) body.clear_notify_bark = true;
    const tgToken = $("#s-tg-token").value.trim(); if (tgToken) body.notify_tg_token = tgToken;
    if ($("#s-tg-clear")?.checked) body.clear_notify_tg_token = true;
    const onepush = $("#s-onepush").value.trim(); if (onepush) body.notify_onepush_config = onepush;
    if ($("#s-onepush-clear")?.checked) body.clear_notify_onepush = true;
    const oldP = $("#s-old-pwd").value, newP = $("#s-new-pwd").value;
    if (newP) { body.old_password = oldP; body.new_password = newP; }
    try { await api("/settings", { method: "PUT", body }); settingsDirty = false; toast("设置已保存"); renderSettings(); }
    catch (e) { toast(e.message, true); }
  });

  $("#s-revoke-sessions").addEventListener("click", async () => {
    if (!confirm("所有其他设备上的登录都将失效，确认？")) return;
    try {
      const r = await api("/sessions/revoke-all", { method: "POST" });
      toast(`已让 ${r.revoked} 个会话失效，当前设备保持登录`);
    } catch (e) { toast(e.message, true); }
  });
  $("#s-fetch-models").addEventListener("click", async ev => {
    ev.target.disabled = true;
    try {
      const models = await api("/ai/models");
      $("#model-list").innerHTML = models.map(m => `<option value="${esc(m)}">`).join("");
      toast(`获取到 ${models.length} 个模型`);
    } catch (e) { toast(e.message, true); }
    ev.target.disabled = false;
  });
  $("#s-ai-test").addEventListener("click", async ev => {
    ev.target.disabled = true; ev.target.textContent = "测试中…";
    const r = await api("/ai/test", { method: "POST" }).catch(e => ({ ok: false, msg: e.message }));
    toast(r.ok ? `✓ AI 连通正常: ${r.reply}` : r.msg, !r.ok);
    ev.target.disabled = false; ev.target.textContent = "测试连通";
  });
  $("#s-classify-now").addEventListener("click", async ev => {
    ev.target.disabled = true; ev.target.textContent = "三省会审中…";
    try { await runGovernanceFlow(); } catch (e) { toast(e.message, true); }
    ev.target.disabled = false; ev.target.textContent = "一键三省六部分拣";
  });
  $("#s-microsoft-copy").addEventListener("click", () => copyText($("#s-microsoft-callback").value));
  $("#s-google-copy")?.addEventListener("click", () => copyText($("#s-google-callback").value));

  // 数据备份与脱敏导出
  const dataResult = msg => {
    const el = $("#s-data-result");
    if (el) el.textContent = msg || "";
  };
  const bindDownload = (id, buildReq, label) => {
    $(id)?.addEventListener("click", async ev => {
      const btn = ev.target;
      const pass = $("#s-backup-pass")?.value || "";
      if (pass && pass.length < 8) {
        dataResult("加密口令至少需要 8 位字符");
        toast("加密口令至少需要 8 位字符", true);
        return;
      }
      btn.disabled = true;
      dataResult(`${label}准备中…`);
      try {
        const { path, opts, fallbackName } = buildReq(pass);
        const size = await downloadFile(path, opts, fallbackName);
        dataResult(`${label}已开始下载（${Math.max(1, Math.round(size / 1024))} KB）`);
        toast(`${label}已开始下载`);
      } catch (e) {
        dataResult(`${label}失败：${e.message}`);
        toast(e.message, true);
      } finally {
        btn.disabled = false;
      }
    });
  };
  bindDownload("#s-backup-db", pass => {
    const includeCred = !$("#s-backup-strip-cred")?.checked;
    if (!pass && includeCred) {
      return { path: "/api/backup/database", opts: { method: "POST" }, fallbackName: "mailhub-backup.sqlite3" };
    }
    return {
      path: "/api/backup/database",
      opts: {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ passphrase: pass, include_credentials: includeCred }),
      },
      fallbackName: pass ? "mailhub-backup.sqlite3.enc" : "mailhub-backup.sqlite3",
    };
  }, "数据库热备");
  bindDownload("#s-export-audit-json", pass => pass ? {
    path: "/api/audit/export",
    opts: {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ format: "json", limit: 5000, passphrase: pass }),
    },
    fallbackName: "mailhub-audit.json.enc",
  } : {
    path: "/api/audit/export?format=json&limit=5000",
    opts: {},
    fallbackName: "mailhub-audit.json",
  }, "审计日志 JSON");
  bindDownload("#s-export-audit-csv", pass => pass ? {
    path: "/api/audit/export",
    opts: {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ format: "csv", limit: 5000, passphrase: pass }),
    },
    fallbackName: "mailhub-audit.csv.enc",
  } : {
    path: "/api/audit/export?format=csv&limit=5000",
    opts: {},
    fallbackName: "mailhub-audit.csv",
  }, "审计日志 CSV");

  $("#s-ntf-test").addEventListener("click", async ev => {
    ev.target.disabled = true;
    const onepush = $("#s-onepush")?.value.trim() || "";
    const r = await api("/notify/test", { method: "POST", body: onepush ? { onepush_config: onepush } : undefined })
      .catch(e => ({ ok: false, msg: e.message }));
    toast(r.msg, !r.ok);
    $("#s-ntf-result").innerHTML = `<span style="color:${r.ok ? "var(--ok-ink)" : "var(--danger)"}">${esc(r.msg)}</span>`;
    ev.target.disabled = false;
  });

  // 自定义规则 CRUD + 模拟器绑定
  const bindRules = () => {
    const rbody = $("#rules-sec-body");
    if (!rbody) return;
    $$("[data-rule-toggle]", rbody).forEach(cb => cb.addEventListener("change", async () => {
      const rule = rules.find(x => x.id === +cb.dataset.ruleToggle);
      if (!rule) return;
      try {
        await api(`/rules/${rule.id}`, { method: "PUT", body: { ...rule, enabled: cb.checked, match_mode: "regex" } });
        toast(cb.checked ? "规则已启用" : "规则已暂停");
        renderSettings();
      } catch (e) { toast(e.message, true); cb.checked = !cb.checked; }
    }));
    $$("[data-rule-edit]", rbody).forEach(b => b.addEventListener("click", () => {
      ruleEditId = +b.dataset.ruleEdit;
      rbody.innerHTML = renderRulesSectionHtml(rules);
      bindRules();
      $("#r-pattern")?.focus();
    }));
    $("#r-cancel-edit")?.addEventListener("click", () => {
      ruleEditId = 0;
      rbody.innerHTML = renderRulesSectionHtml(rules);
      bindRules();
    });
    $$("[data-rule-del]", rbody).forEach(b => b.addEventListener("click", async () => {
      if (!confirm("删除这条自定义规则？")) return;
      const id = +b.dataset.ruleDel;
      if (ruleEditId === id) ruleEditId = 0;
      await api(`/rules/${id}`, { method: "DELETE" });
      toast("规则已删除"); renderSettings();
    }));
    $("#r-preview")?.addEventListener("click", async ev => {
      const out = $("#r-preview-out");
      ev.target.disabled = true; ev.target.textContent = "模拟中…";
      try {
        const res = await api("/rules/preview", {
          method: "POST",
          body: {
            field: $("#r-field").value,
            pattern: $("#r-pattern").value,
            category: $("#r-cat").value,
            match_mode: $("#r-mode").value,
          },
        });
        out.innerHTML = `<div class="rule-preview-box">
          <div style="margin-bottom:6px">
            扫描最近 <b>${res.scanned}</b> 封邮件，命中 <b>${res.matched}</b> 封，其中 <b>${res.would_change}</b> 封分类将变更${res.skipped_risky ? `，<span class="badge risk-high">跳过 ${res.skipped_risky} 封中高风险/可疑邮件</span>` : ""}。
            <span class="faint">（实际正则：<code>${esc(res.regex)}</code>）</span>
          </div>
          ${res.samples.length ? res.samples.map(sp => `
            <div class="rule-sample-row">
              <span class="badge cat-${esc(sp.current_category)}">${esc(sp.current_category)}</span>
              ${sp.skipped_risky
                ? `<span class="badge risk-medium">风险保护不自动覆盖</span>`
                : `<span>→</span><span class="badge cat-${esc(sp.target_category)}">${esc(sp.target_category)}</span>`}
              <span class="subj" title="${esc(sp.subject)}">${esc(sp.subject)}</span>
              <span class="from">${esc(sp.sender_addr)}</span>
            </div>`).join("") : `<div class="faint">当前收件箱暂无匹配样本，保存后会对新邮件生效。</div>`}
        </div>`;
      } catch (e) {
        out.innerHTML = `<div class="governance-error">${esc(e.message)}</div>`;
      }
      ev.target.disabled = false; ev.target.textContent = "预览命中";
    });
    $("#r-add")?.addEventListener("click", async () => {
      const payload = {
        name: $("#r-name").value.trim(),
        field: $("#r-field").value,
        pattern: $("#r-pattern").value,
        category: $("#r-cat").value,
        priority: +$("#r-prio").value || 100,
        enabled: true,
        match_mode: $("#r-mode").value,
      };
      try {
        if (ruleEditId) {
          const orig = rules.find(x => x.id === ruleEditId);
          payload.enabled = orig ? !!orig.enabled : true;
          await api(`/rules/${ruleEditId}`, { method: "PUT", body: payload });
          ruleEditId = 0;
          toast("规则已更新");
        } else {
          await api("/rules", { method: "POST", body: payload });
          toast("规则已添加");
        }
        renderSettings();
      } catch (e) { toast(e.message, true); }
    });
    const runApplyRules = async (batch = false) => {
      const r = await api("/rules/apply", { method: "POST", body: { batch } });
      let msg = `规则已应用：扫描 ${r.scanned} 封，更新 ${r.updated} 封`;
      if (r.skipped_risky) msg += `（跳过 ${r.skipped_risky} 封风险/可疑邮件）`;
      if (r.remaining) msg += `；剩余 ${r.remaining} 封可继续分批应用`;
      else if (r.reversible) msg += "（可在安全中心撤销）";
      toast(msg);
      refreshBadge();
    };
    $("#r-apply-all")?.addEventListener("click", async ev => {
      ev.target.disabled = true; ev.target.textContent = "应用中…";
      try {
        await runApplyRules(false);
      } catch (e) {
        if (e.status === 409 && confirm(`${e.message}\n\n是否立即分批应用前 500 封（每批均可独立撤销）？`)) {
          try { await runApplyRules(true); } catch (e2) { toast(e2.message, true); }
        } else {
          toast(e.message, true);
        }
      }
      ev.target.disabled = false; ev.target.textContent = "立即将启用规则应用到现有邮件";
    });
  };
  bindRules();

  $$("details.set-sec", el).forEach(d => d.addEventListener("toggle", () => {
    if (d.open) opened.add(d.dataset.sec); else opened.delete(d.dataset.sec);
    saveSettingsOpen();
  }));
  if (focus) {
    $(`details.set-sec[data-sec="${CSS.escape(focus)}"]`, el)?.scrollIntoView({ block: "start", behavior: "smooth" });
    history.replaceState(null, "", "#/settings");
  }
  loadDeployStatus();
}

async function loadDeployStatus() {
  const box = $("#s-deploy");
  if (!box) return;
  let st, connData;
  try {
    [st, connData] = await Promise.all([api("/oauth/status"), api("/connectors").catch(() => ({ items: [] }))]);
  } catch (e) { box.innerHTML = `<div class="err">${esc(e.message)}</div>`; return; }
  const badge = c => c.ok
    ? '<span class="badge cat-通知">通过</span>'
    : (c.optional ? '<span class="badge cat-未分类">可选</span>'
      : '<span class="badge risk-high">失败</span>');
  const checks = (st.checks || []).map(c =>
    `<div class="set-row"><div class="l">${esc(c.name)}<small>${esc(c.detail || "")}</small></div>${badge(c)}</div>`).join("");
  const channels = Object.entries(st.channels || {}).map(([, v]) => {
    const methods = v.methods || [];
    const mode = methods.length ? methods.map(m => METHOD_TAGS[m] || m).join(" / ") : "暂不可用";
    const oauth = methods.some(m => m.startsWith("oauth"));
    return `<div class="set-row"><div class="l">${esc(v.label)}<small>${esc(mode)}</small></div>`
      + `<span class="badge ${oauth ? "cat-通知" : "cat-未分类"}">${oauth ? "OAuth" : (methods.length ? "授权码" : "不可用")}</span></div>`;
  }).join("");
  const connectorsHtml = (connData.items || []).map(c =>
    `<div class="set-row"><div class="l">接入器：${esc(c.key)} (${esc(c.protocol)})<small>${esc(c.description || "")}</small></div>
      <span class="badge cat-订阅">已注册</span></div>`).join("");
  const reauth = st.accounts?.reauth_required || [];
  const status = box.closest("details")?.querySelector(".sec-status");
  if (status) status.textContent = !st.ok ? "有失败项" : (reauth.length ? `${reauth.length} 个账户待重新授权` : "全部通过");
  box.innerHTML = `
    <div class="provider-help">部署完成后打开本页即可确认回调域名、各服务商登录方式、已注册邮件接入器和待重新授权账户。</div>
    ${reauth.length ? `<div class="err">⚠ ${reauth.length} 个账户需要重新授权：${esc(reauth.map(r => `${r.provider}/${r.email}`).join("、"))}</div>` : ""}
    ${connectorsHtml}${checks}${channels}`;
}

/* ---------- 弹窗 ---------- */

// 弹窗正在执行不可撤回的请求时置真：Esc 与点遮罩不再关闭弹窗
let modalBusy = false;

function openModal(html) {
  if ($("#modal-mask").classList.contains("hidden")) {
    lastModalOpener = document.activeElement;
  }
  const modal = $("#modal");
  modal.innerHTML = html;
  $("#modal-mask").classList.remove("hidden");
  const first = focusableIn(modal)[0];
  if (first) first.focus();
}
function closeModal() {
  $("#modal-mask").classList.add("hidden");
  $("#modal").innerHTML = "";
  if (lastModalOpener && lastModalOpener.isConnected) {
    lastModalOpener.focus();
  }
  lastModalOpener = null;
}
$("#modal-mask").addEventListener("click", ev => { if (ev.target.id === "modal-mask" && !modalBusy) closeModal(); });

/* ---------- 启动 ---------- */
boot();
