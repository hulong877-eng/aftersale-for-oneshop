/* 共享 API 封装：统一信封 {code,data} 处理 + 工具函数 */
const API_BASE = "/api/v1";

async function api(path, method = "GET", body = null, token = null) {
  const headers = {};
  if (token) headers["Authorization"] = `Bearer ${token}`;
  if (body) headers["Content-Type"] = "application/json";
  const resp = await fetch(API_BASE + path, {
    method,
    headers,
    body: body ? JSON.stringify(body) : null,
  });
  let payload = null;
  try { payload = await resp.json(); } catch (e) { /* 非 JSON */ }
  if (!resp.ok) {
    const msg = (payload && (payload.message || payload.detail)) || `HTTP ${resp.status}`;
    const err = new Error(msg);
    err.status = resp.status;
    err.payload = payload;
    throw err;
  }
  return payload ? payload.data : null;
}

function toast(msg, isErr = false) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.className = isErr ? "err" : "";
  t.style.display = "block";
  clearTimeout(t._timer);
  t._timer = setTimeout(() => (t.style.display = "none"), 3600);
}

function fmtTime(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "-";  // 空值/占位符（如 "-"）不得渲染成 Invalid Date
  return d.toLocaleString("zh-CN", { hour12: false });
}

function fmtMoney(v) {
  return Number(v || 0).toFixed(2);
}

let AFTER_SALE_REASONS = []; let SHIPPING_MODES = {}; let AFTER_SALE_TYPES = {}; let REASON_GROUPS = {};
const CLAIM_TYPES = {}; const STATUS_NAMES = {}; const RISK_NAMES = {};
const EXPECT_NAMES = {}; const VERDICT_NAMES = {}; const ROUTE_NAMES = {}; const FREIGHT_NAMES = {};

/* 会话持久化：跨页面导航不掉线（token 存 localStorage，三个端共用一套 UI） */
function saveSession(key, obj) { localStorage.setItem(key, JSON.stringify(obj)); }
function loadSession(key) { try { return JSON.parse(localStorage.getItem(key) || "null"); } catch (e) { return null; } }
function clearSession(key) { localStorage.removeItem(key); }

/* 枚举展示名单一来源：后端 /meta/enums（新增枚举只改后端，前端不再硬编码） */
async function loadEnums() {
  try {
    const d = await api("/meta/enums");
    Object.assign(CLAIM_TYPES, d.CLAIM_TYPES || {});
    Object.assign(STATUS_NAMES, d.STATUS_NAMES || {});
    Object.assign(RISK_NAMES, d.RISK_NAMES || {});
    Object.assign(EXPECT_NAMES, d.EXPECT_NAMES || {});
    Object.assign(VERDICT_NAMES, d.VERDICT_NAMES || {});
    Object.assign(ROUTE_NAMES, d.ROUTE_NAMES || {});
    Object.assign(FREIGHT_NAMES, d.FREIGHT_NAMES || {});
    AFTER_SALE_REASONS = d.AFTER_SALE_REASONS || [];
    SHIPPING_MODES = d.SHIPPING_MODES || {};
    AFTER_SALE_TYPES = d.AFTER_SALE_TYPES || {};
    REASON_GROUPS = d.REASON_GROUPS || {};
  } catch (e) {
    console.warn("枚举元数据加载失败，回退展示原始值", e);
  }
}
let _enumsReady = null;
/* 页面渲染前应 await enumsReady()：否则首帧会把枚举原值直接显示出来 */
function enumsReady() {
  return _enumsReady || Promise.resolve();
}
_enumsReady = loadEnums();

function statusBadge(s) {
  return `<span class="badge ${s}">${STATUS_NAMES[s] || s}</span>`;
}
function riskBadge(r) {
  return `<span class="badge ${r}">${RISK_NAMES[r] || r}</span>`;
}
function routeBadge(r) {
  if (!r) return "";
  return `<span class="badge ROUTE_${r}">${ROUTE_NAMES[r] || r}</span>`;
}
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

/* 链接协议白名单：仅允许 http/https，其余（javascript:/data: 等）返回空串（防 XSS） */
function safeUrl(u) {
  try {
    const proto = new URL(u, location.origin).protocol;
    return proto === "http:" || proto === "https:" ? u : "";
  } catch (e) {
    return "";
  }
}

/* SLA 倒计时：返回 "01:23:45" 或 "已超时" */
function countdown(iso) {
  if (!iso) return "-";
  const diff = new Date(iso).getTime() - Date.now();
  if (diff <= 0) return "已超时";
  const h = Math.floor(diff / 3600000);
  const m = Math.floor((diff % 3600000) / 60000);
  const s = Math.floor((diff % 60000) / 1000);
  return [h, m, s].map((v) => String(v).padStart(2, "0")).join(":");
}

/* ===== 交互三态组件（列表容器统一入口：加载 / 空 / 错误+重试） ===== */
function uiLoading(container) {
  container.innerHTML = '<div class="loading"><span class="spinner"></span>加载中…</div>';
}
function uiEmpty(container, msg) {
  container.innerHTML = '<div class="empty">' + esc(msg || "暂无数据") + "</div>";
}
function uiError(container, msg, retryFn) {
  container.innerHTML = "";
  const box = document.createElement("div");
  box.className = "error-box";
  box.textContent = msg || "加载失败";
  if (retryFn) {
    const btn = document.createElement("button");
    btn.className = "ghost small";
    btn.textContent = "重试";
    btn.onclick = retryFn;
    box.appendChild(btn);
  }
  container.appendChild(box);
}
/* ===== 应用外壳：统一头部（品牌 / 导航 / 当前用户 / 退出） ===== */
function renderShell(opts = {}) {
  const host = document.getElementById("appHeader");
  if (!host) return;
  const role = opts.role || "buyer";
  const user = opts.user || null;
  const brandHref = role === "buyer" ? "orders.html" : role === "CS" ? "cs.html" : "ops.html";
  const defaults = {
    buyer: [["orders.html", "我的订单"], ["aftersales.html", "售后记录"]],
    CS: [["cs.html", "工作台"], ["ops.html", "运营后台"]],
    ADMIN: [["ops.html", "运营后台"], ["cs.html", "客服工作台"]],
  };
  const nav = opts.nav || defaults[role] || [];
  const page = location.pathname.split("/").pop() || "orders.html";
  const navHtml = nav
    .map(([href, label]) => `<a href="${href}"${href === page ? ' class="active"' : ""}>${label}</a>`)
    .join("");
  let userHtml;
  if (user) {
    const initial = esc(String(user).trim().charAt(0).toUpperCase() || "?");
    const logout = opts.logoutKey
      ? `<button class="ghost small" onclick="logoutAndGo('${opts.logoutKey}', '${opts.logoutHref || "orders.html"}')">退出</button>`
      : "";
    userHtml = `<div class="appuser"><span class="avatar">${initial}</span><span class="who">${esc(user)}</span>${opts.roleLabel ? `<span class="role-chip">${esc(opts.roleLabel)}</span>` : ""}${logout}</div>`;
  } else {
    userHtml = '<div class="appuser"><span class="pill">未登录</span></div>';
  }
  host.innerHTML = `
    <header class="appbar">
      <a class="brand" href="${brandHref}">
        <span class="brand-mark">🛡️</span>
        <span class="brand-text"><strong>售后中枢</strong><small>智能售后工单系统</small></span>
      </a>
      <nav class="appnav">${navHtml}</nav>
      ${userHtml}
    </header>`;
}

function logoutAndGo(key, href) {
  clearSession(key);
  location.href = href;
}