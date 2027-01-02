// —— 职责：全局状态、会话密码、BASE 与 api() 请求封装 ——
import { TrimApp } from './vendor/trimjs.js';

const app = window.mobileStartup?.app || new TrimApp();
const $ = (id) => document.getElementById(id);

// —— 通用小工具：路径输入解析/合并、乱序回包守卫 ——
function normalizePathList(value) {
  return String(value || '').split(/\r?\n|,\s*(?=\/vol\d+\/)/).map(s => s.trim()).filter(Boolean);
}
function mergePaths(base, extra) {
  return [...new Set([...base, ...extra])];
}
// 乱序回包守卫：next() 发起一次请求，isCurrent(seq) 判断回包是否仍是最新，invalidate() 作废在途回包
function createStaleGuard() {
  let seq = 0;
  return { next: () => ++seq, isCurrent: s => s === seq, invalidate: () => { seq++; } };
}
let cfg = null;
let listing = null;
const listGuard = createStaleGuard();    // list 乱序回包守卫
const browseGuard = createStaleGuard();  // browse 乱序回包守卫
let sources = [];
let vault = [];
let vaultLoaded = false;  
let vaultPromise = null;  

let sessionPassword = '';
let sessionPasswordEncoding = '';
let sessionPasswordPath = '';
function clearSessionPassword() {
  sessionPassword = '';
  sessionPasswordEncoding = '';
  sessionPasswordPath = '';
  updatePasswordButton();
}
function setSessionPassword(pwd, encoding, path) {
  sessionPassword = pwd || '';
  sessionPasswordEncoding = encoding || '';
  sessionPasswordPath = path || '';
  updatePasswordButton();
}
// 未绑定包的密码也允许试用一次，否则「先设密码再打开」失效

function cachedPasswordFor(path) {
  if (!sessionPassword) return { password: '', passwordEncoding: '' };
  if (sessionPasswordPath === path || !sessionPasswordPath) {
    return { password: sessionPassword, passwordEncoding: sessionPasswordEncoding };
  }
  return { password: '', passwordEncoding: '' };
}
// 当前密码框请求（队列由 04-password.js 管理）
let pending = null;
// 按任务 ID 存参数，避免串台
const jobParams = new Map();

const BASE = (() => {
  const p = location.pathname.replace(/index\.html?$/i, '');
  return p.endsWith('/') ? p : p + '/';
})();

// 受后端单账号并发配额限制的接口：最多占 3 个槽，留 1 槽给未走闸门的请求
const QUOTA_API_PATHS = new Set(['/api/list', '/api/preview', '/api/probe', '/api/batch-precheck']);
const QUOTA_MAX_CONCURRENCY = 3;
let quotaActiveCount = 0;
const quotaWaiters = [];

function callerAbortError() {
  const err = new Error('请求已取消');
  err.name = 'AbortError';
  return err;
}
function pumpQuotaQueue() {
  while (quotaActiveCount < QUOTA_MAX_CONCURRENCY && quotaWaiters.length) {
    const item = quotaWaiters.shift();
    if (item.signal) item.signal.removeEventListener('abort', item.onAbort);
    if (item.timer != null) clearTimeout(item.timer);
    if (item.signal && item.signal.aborted) { item.reject(callerAbortError()); continue; }
    quotaActiveCount++;
    item.resolve();
  }
}
function acquireQuotaSlot(signal, waitMs) {
  if (signal && signal.aborted) return Promise.reject(callerAbortError());
  return new Promise((resolve, reject) => {
    const item = { signal, resolve, reject, onAbort: null, timer: null };
    const finish = (fn, value) => {
      const i = quotaWaiters.indexOf(item);
      if (i >= 0) quotaWaiters.splice(i, 1);
      if (item.timer != null) clearTimeout(item.timer);
      if (signal) signal.removeEventListener('abort', item.onAbort);
      fn(value);
    };
    item.onAbort = () => finish(reject, callerAbortError());
    if (signal) signal.addEventListener('abort', item.onAbort, { once: true });
    if (Number.isFinite(waitMs) && waitMs >= 0) {
      item.timer = setTimeout(() => finish(reject, new Error('请求超时，请稍后重试')), waitMs);
    }
    quotaWaiters.push(item);
    pumpQuotaQueue();
  });
}
function releaseQuotaSlot() {
  if (quotaActiveCount > 0) quotaActiveCount--;
  pumpQuotaQueue();
}
function waitQuotaRetry(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal && signal.aborted) { reject(callerAbortError()); return; }
    const onAbort = () => { clearTimeout(timer); reject(callerAbortError()); };
    const timer = setTimeout(() => {
      if (signal) signal.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    if (signal) signal.addEventListener('abort', onAbort, { once: true });
  });
}

async function api(path, method = 'GET', payload = null, timeoutMs = 30000, signal = null) {
  const limited = QUOTA_API_PATHS.has(String(path).split('?')[0]);
  const maxAttempts = limited ? 3 : 1;
  const deadline = Date.now() + timeoutMs;
  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    const remaining = Math.max(0, deadline - Date.now());
    if (limited) await acquireQuotaSlot(signal, remaining);
    let data, failure, failed = false;
    try {
      data = await apiOnce(path, method, payload, Math.max(1, deadline - Date.now()), signal);
    } catch (e) {
      failed = true;
      failure = e;
    } finally {
      if (limited) releaseQuotaSlot();
    }
    if (!failed) return data;
    if (!limited || failure.status !== 429 || attempt >= maxAttempts - 1) throw failure;
    if (signal && signal.aborted) throw callerAbortError();
    const left = deadline - Date.now();
    if (left <= 0) throw new Error('请求超时，请稍后重试');
    // 仅配额接口的 429 自动重试最多 2 次，退避带随机抖动且不突破总超时
    const delay = Math.min(left, Math.round(attempt === 0 ? 200 + Math.random() * 250 : 450 + Math.random() * 350));
    await waitQuotaRetry(delay, signal);
  }
  throw new Error('请求失败');
}

async function apiOnce(path, method, payload, timeoutMs, signal) {
  const init = { method, headers: {} };
  if (payload) { init.headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(payload); }
  // NAS 网络请求可能长时间挂起，故设超时
  const ctrl = new AbortController();
  init.signal = ctrl.signal;
  let callerAborted = false;
  const onAbort = () => { callerAborted = true; ctrl.abort(); };
  if (signal) {
    if (signal.aborted) onAbort();
    else signal.addEventListener('abort', onAbort, { once: true });
  }
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  const abortError = () => {
    if (callerAborted) { const err = new Error('请求已取消'); err.name = 'AbortError'; return err; }
    return new Error('请求超时，请稍后重试');
  };
  let r, data = null;
  // 定时器必须在 finally 清理，否则失败请求泄漏 timeout
  
  try {
    try {
      r = await fetch(BASE + path.replace(/^\//, ''), init);
    } catch (e) {
      if (e.name === 'AbortError') throw abortError();
      if (e instanceof TypeError) {
        const netErr = new Error('无法连接服务，请检查网络后重试');
        netErr.networkError = true;
        throw netErr;
      }
      throw e;
    }
    // 解析也计入超时，否则服务端不发 body 时请求永久挂起、in-flight 难复位
    try {
      data = await r.json();
    } catch (e) {
      if (e.name === 'AbortError') throw abortError();
      data = null;
    }
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener('abort', onAbort);
  }
  if (!r.ok || (data && data.ok === false)) {
    const statusText = {
      400: '请求参数有误', 401: '身份验证未通过或需要密码', 403: '没有执行该操作的权限',
      404: '请求的内容或接口不存在', 409: '操作与当前状态冲突，请刷新后重试',
      413: '提交的数据过大', 429: '操作过于频繁或服务繁忙，请稍后重试',
      500: '服务器内部错误，请稍后重试', 502: '网关连接失败，请稍后重试',
      503: '服务繁忙，请稍后重试', 504: '服务响应超时，请稍后重试',
    };
    const err = new Error((data && data.error) || statusText[r.status] || ('HTTP ' + r.status));
    err.status = r.status;
    err.needPassword = !!(data && data.needPassword);
    err.errorCode = (data && data.errorCode) || '';
    throw err;
  }
  if (!data || typeof data !== 'object') throw new Error('服务返回数据格式异常，请稍后重试');
  return data;
}

// —— 职责：标签页切换与服务状态轮询 ——
let activeTab = 'extract';
let startupPath = new URLSearchParams(location.search).get('path');
const allTabs = () => [...document.querySelectorAll('.tab')];
function showTab(name) {
  const changed = activeTab !== name;
  if (changed && !cfg) document.documentElement.dataset.startupTab = name;
  if (changed && activeTab === 'extract') {
    startupPath = null;
    clearAutoStartPending();
  }
  if (changed && activeTab === 'tasks' && name !== 'tasks' && typeof clearDownloadPoll === 'function') {
    clearDownloadPoll();
  }
  activeTab = name;
  const tabs = allTabs();
  for (const t of tabs) {
    const on = t.dataset.tab === name;
    t.classList.toggle('active', on);
    t.setAttribute('aria-selected', on ? 'true' : 'false');
    t.tabIndex = on ? 0 : -1;  
  }
  for (const p of document.querySelectorAll('.panel')) {
    const on = p.id === 'panel-' + name;
    p.hidden = !on;
    p.setAttribute('aria-hidden', on ? 'false' : 'true');
  }
  const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (changed) document.body.scrollTo({ top: 0, behavior: reduce ? 'auto' : 'smooth' });
  if (!cfg) return;
  if (name === 'settings') { loadVault(); loadAuthorizations(); }
  else if (changed) maskVaultPasswords();
  if (name === 'tasks') {
    startMonitor(); loadRecoveries(); refreshDownloads();
    if (typeof scheduleDownloadPoll === 'function') scheduleDownloadPoll();
  }
  // 离开任务页后，monitorTick 在空闲时自行停止。
}
for (const t of document.querySelectorAll('.tab')) {
  t.onclick = () => showTab(t.dataset.tab);
  
  t.addEventListener('keydown', (e) => {
    const tabs = allTabs();
    const i = tabs.indexOf(t);
    let next = null;
    if (e.key === 'ArrowRight') next = tabs[(i + 1) % tabs.length];
    else if (e.key === 'ArrowLeft') next = tabs[(i + tabs.length - 1) % tabs.length];
    else if (e.key === 'Home') next = tabs[0];
    else if (e.key === 'End') next = tabs[tabs.length - 1];
    if (!next) return;
    e.preventDefault();
    showTab(next.dataset.tab);
    next.focus();
  });
}


let statusMsg = '';
function setStatus(ok, text) {
  const el = $('conn-status');
  if (!el) return;
  statusMsg = ok ? '' : (text || '连接失败');
  el.hidden = !statusMsg;
  el.textContent = statusMsg;
}
// 服务状态并入任务轮询（monitorTick）：任务页/监控期间每轮 /api/jobs 的结果已能反映连接状态，
// 不再另跑 3s 一次的 /api/ping 定时器，避免两条轮询并存与慢网堆叠。
window.addEventListener('pagehide', () => {
  if (!document.persisted) stopMonitor();
});
window.addEventListener('pageshow', (e) => {
  if (e.persisted && cfg) startMonitor();
});

// —— 职责：飞牛主题同步与固定偏好 ——
// 跟随模式先读取当前飞牛窗口，SDK 返回的主题始终优先。
const themeChoices = {
  auto: '跟随系统',
  dark: '固定深色',
  light: '固定浅色',
};
const themeKey = 'com.yu.yuzip.theme';
const hostThemeKey = 'com.yu.yuzip.hostTheme';
const hostFrame = window.startupFrame;
delete window.startupFrame;
let startupTheme = window.mobileStartup?.theme;
delete window.mobileStartup;
let themeMode = 'auto', hostTheme = null, themeSeq = 0;
try {
  const saved = localStorage.getItem(themeKey);
  if (Object.hasOwn(themeChoices, saved)) themeMode = saved;
} catch {}
function backgroundRGBA(color) {
  if (/^rgba?\(/.test(color)) return color.match(/[\d.]+/g).map(Number);
  // 浏览器可能保留 color(srgb …)、oklch(…) 等写法。只转换 CSS 色值，不读取页面像素。
  if (!color || !CSS.supports('color', color)) return null;
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 1;
  const ctx = canvas.getContext('2d');
  if (!ctx) return null;
  ctx.fillStyle = color;
  ctx.fillRect(0, 0, 1, 1);
  const [r,g,b,a] = ctx.getImageData(0, 0, 1, 1).data;
  return [r,g,b,a / 255];
}
function frameTheme(frame) {
  // 飞牛桌面的 html.class 与当前主题可能不同。以下 DOM 仅用于首屏，移动端可能没有这些节点。
  const mode = frame.ownerDocument.body?.getAttribute('theme-mode');
  if (mode === 'dark' || mode === 'light') return mode;

  // 底板和内容区是兄弟节点。限定到当前窗口，避免读到其他应用或桌面背景。
  const shell = frame.closest('.trim-ui__app-layout--window');
  const backdrop = shell?.querySelector(':scope > .trim-ui__app-layout--background');
  let remaining = 1, brightness = 0, scheme;
  for (let el = backdrop || frame; el; el = el.parentElement || el.getRootNode().host) {
    const style = getComputedStyle(el);
    const declared = style.colorScheme?.replace(/\bonly\b/g, '').trim();
    if (!scheme && (declared === 'dark' || declared === 'light')) scheme = declared;
    const rgba = backgroundRGBA(style.backgroundColor);
    if (!rgba) break;
    const [r,g,b,a = 1] = rgba;
    brightness += remaining * a * (0.299*r + 0.587*g + 0.114*b);
    remaining *= 1 - a;
    // 即使后面一层全黑或全白也不改变判断时，不必继续查找。
    if (brightness >= 128) return 'light';
    if (brightness + 255 * remaining < 128) return 'dark';
    if (el === shell || style.backgroundImage !== 'none') break;
  }
  // 飞牛浅色桌面会移除 theme-mode。只有当前桌面窗口的底色无法判定时才用这个信号。
  if (shell && mode === null) return 'light';
  return scheme;
}
function initialTheme() {
  try {
    const mode = hostFrame && frameTheme(hostFrame);
    if (mode) return mode;
  } catch { /* 宿主不可访问时仍可直接启动。 */ }
  try { if (localStorage.getItem(hostThemeKey) === 'dark') return 'dark'; } catch {}
  return 'light';
}
function drawTheme() {
  const label = themeChoices[themeMode];
  const effective = themeMode === 'auto' ? (hostTheme || initialTheme()) : themeMode;
  document.documentElement.dataset.theme = effective;
  document.documentElement.dataset.themeMode = themeMode;
  $('theme-label').textContent = label;
  const btn = $('theme-toggle');
  btn.title = label + (themeMode === 'auto' && hostTheme ? '（飞牛' + (effective === 'dark' ? '深色' : '浅色') + '）' : '') + '，点击切换到' + themeChoices[nextTheme()];
  btn.setAttribute('aria-label', btn.title);
}
function nextTheme() {
  return { auto: 'dark', dark: 'light', light: 'auto' }[themeMode];
}
// TrimJS 0.7 的移动端没有 $on。设备外观变化仅触发重读，飞牛固定主题始终优先。
const deviceScheme = window.matchMedia?.('(prefers-color-scheme: dark)');
function acceptHostTheme(value) {
  const setting = value?.theme ?? value?.nightMode ?? value;
  const mode = (setting === 'auto' || setting === 'system') && deviceScheme
    ? (deviceScheme.matches ? 'dark' : 'light') : setting;
  if (mode !== 'dark' && mode !== 'light') return;
  ++themeSeq;
  if (hostTheme !== mode) {
    // 外层底色只决定本次首帧，缓存只记飞牛实际确认的值。
    try { localStorage.setItem(hostThemeKey, mode); } catch {}
    hostTheme = mode;
    drawTheme();
  }
}
async function refreshHostTheme() {
  const seq = ++themeSeq;
  const pending = startupTheme;
  startupTheme = null;
  if (themeMode !== 'auto' || document.hidden) return;
  try {
    const config = await (pending || app.getPlatformConfig());
    if (seq === themeSeq && !document.hidden) acceptHostTheme(config);
  } catch { /* 桥接不可用时保留当前显示的主题。 */ }
}
$('theme-toggle').onclick = () => {
  themeMode = nextTheme();
  try { localStorage.setItem(themeKey, themeMode); }
  catch { toast('浏览器无法保存主题，本次窗口仍生效'); }
  drawTheme();
  refreshHostTheme();
};
window.addEventListener('storage', event => {
  if (event.key !== themeKey && event.key !== null) return;
  themeMode = Object.hasOwn(themeChoices, event.newValue) ? event.newValue : 'auto';
  drawTheme();
  refreshHostTheme();
});
drawTheme();
refreshHostTheme();
(async () => {
  try {
    await app.ready();
    if (app.isWeb !== true || app.isStandaloneWeb !== false) return;
    await app.$on('os/theme', acceptHostTheme);
  } catch { /* 宿主初始化失败时仍可通过页面生命周期事件重试读取。 */ }
})();
if (deviceScheme?.addEventListener) deviceScheme.addEventListener('change', refreshHostTheme);
else deviceScheme?.addListener?.(refreshHostTheme);
window.addEventListener('focus', refreshHostTheme);
// 仅跳过首次加载自带的 pageshow，避免作废首个回复。移动端恢复时未必带 persisted 标志。
let firstPageShow = true;
window.addEventListener('pageshow', event => {
  if (!firstPageShow || event.persisted) refreshHostTheme();
  firstPageShow = false;
});
window.addEventListener('pagehide', () => { ++themeSeq; });
document.addEventListener('resume', refreshHostTheme);
document.addEventListener('visibilitychange', refreshHostTheme);

// —— 职责：toast、弹窗焦点陷阱与文本复制 ——
let toastTimer = null;
function toast(msg, type = 'info') {
  const el = $('toast');
  const kind = ['info', 'success', 'warning', 'error'].includes(type) ? type : 'info';
  el.textContent = msg;
  el.dataset.type = kind;
  el.setAttribute('role', kind === 'error' || kind === 'warning' ? 'alert' : 'status');
  el.hidden = false;
  el.title = '点击关闭提示（也可按 Esc）';
  clearTimeout(toastTimer);
  const delay = kind === 'error' ? 6000 : kind === 'warning' ? 5000 : 3600;
  toastTimer = setTimeout(() => { el.hidden = true; }, delay);
}
$('toast').addEventListener('click', () => {
  clearTimeout(toastTimer);
  $('toast').hidden = true;
});
// 值快照只存内存，避免密码经 dataset 落进 DOM 属性
const fieldErrorValues = new WeakMap();
function setFieldError(input, message) {
  if (!input) return;
  clearFieldError(input);
  input.setAttribute('aria-invalid', 'true');
  const err = document.createElement('p');
  err.className = 'field-error';
  err.id = (input.id || 'field') + '-error';
  err.textContent = message;
  const anchor = input.closest('.pwd-field') || input;
  anchor.insertAdjacentElement('afterend', err);
  const ids = (input.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
  if (!ids.includes(err.id)) ids.push(err.id);
  input.setAttribute('aria-describedby', ids.join(' '));
  fieldErrorValues.set(input, input.value ?? '');
  if (!input.dataset.fieldErrorBound) {
    input.addEventListener('input', () => clearFieldError(input));
    input.addEventListener('change', () => {
      if (input.value !== fieldErrorValues.get(input)) clearFieldError(input);
    });
    input.dataset.fieldErrorBound = '1';
  }
}
function clearFieldError(input) {
  if (!input) return;
  fieldErrorValues.delete(input);
  const id = (input.id || 'field') + '-error';
  input.removeAttribute('aria-invalid');
  const ids = (input.getAttribute('aria-describedby') || '').split(/\s+/).filter(token => token && token !== id);
  if (ids.length) input.setAttribute('aria-describedby', ids.join(' '));
  else input.removeAttribute('aria-describedby');
  const anchor = input.closest('.pwd-field') || input;
  const next = anchor.nextElementSibling;
  if (next && next.classList.contains('field-error')) next.remove();
}

// 弹窗回调队列：同一时刻只处理一项，结束后再取下一项
function createCallbackQueue(deliver) {
  const items = [];
  const cooldownMs = 250;
  let busy = false;
  let finish = null;
  let current = null;
  let pumpTimer = null;
  let cooldownUntil = 0;
  function pump() {
    if (busy || !items.length) return;
    // 关闭上一条后的短冷却内不弹出下一条，避免双击第二击落到新弹窗确认键上。
    const wait = cooldownUntil - Date.now();
    if (wait > 0) {
      if (pumpTimer == null) pumpTimer = setTimeout(() => { pumpTimer = null; pump(); }, wait);
      return;
    }
    busy = true;
    const item = items.shift();
    current = item;
    finish = () => {
      if (!busy) return;
      busy = false;
      cooldownUntil = Date.now() + cooldownMs;
      finish = null;
      current = null;
      pump();
    };
    deliver(item, finish);
  }
  return {
    push(item) { items.push(item); pump(); },
    finish() { if (finish) finish(); },
    get current() { return current; },
  };
}


const MODAL_IDS = ['alert-modal', 'pwd-modal', 'vault-edit-modal', 'backup-modal', 'browse-modal', 'size-confirm-modal', 'download-history-modal'];
const modalStack = [];
let modalZSeq = 1000;
function isModalElementVisible(el) {
  if (!el || el.hidden) return false;
  if (typeof document.contains === 'function' && !document.contains(el)) return false;
  if (el.closest && el.closest('[hidden]')) return false;
  return true;
}
function topModalEntry() {
  for (let i = modalStack.length - 1; i >= 0; i--) {
    if (isModalElementVisible(modalStack[i].el)) return modalStack[i];
  }
  return null;
}
function anyModalOpen() {
  return !!topModalEntry();
}
function openModal(id, focusSelector) {
  const el = $(id);
  if (!el) return;
  const idx = modalStack.findIndex(item => item.el === el);
  const trigger = idx >= 0 ? modalStack[idx].trigger : document.activeElement;
  if (idx >= 0) modalStack.splice(idx, 1);
  modalStack.push({ id, el, trigger });
  el.hidden = false;
  // 单调递增 z-index 保证后开或重新置顶的弹窗始终在最上层
  el.style.zIndex = String(++modalZSeq);
  document.body.style.overflow = 'hidden';
  document.querySelector('.app')?.setAttribute('inert', '');
  const box = el.querySelector('.modal-box');
  if (box) { box.tabIndex = -1; box.scrollTop = 0; }
  const target = (focusSelector && el.querySelector(focusSelector)) ||
    el.querySelector('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled])');
  if (target) setTimeout(() => { if (topModalEntry()?.el === el) target.focus(); }, 0);
}
function restoreModalFocus(closedEntry, wasTop) {
  const top = topModalEntry();
  if (!top) {
    document.body.style.overflow = '';
    document.querySelector('.app')?.removeAttribute('inert');
  }
  if (!wasTop) return;
  const trigger = closedEntry.trigger;
  // 延迟到当前按键事件结束再归还焦点，避免回车关闭弹窗后同一次回车又激活触发按钮重开弹窗。
  setTimeout(() => {
    const currentTop = topModalEntry();
    if (!currentTop) {
      if (isModalElementVisible(trigger) && typeof trigger.focus === 'function') trigger.focus();
      return;
    }
    if (isModalElementVisible(trigger) && currentTop.el.contains && currentTop.el.contains(trigger)) {
      trigger.focus();
      return;
    }
    const next = currentTop.el.querySelector('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled])') || currentTop.el.querySelector('.modal-box');
    if (next) next.focus();
  }, 0);
}
function closeModal(id) {
  const el = $(id);
  if (!el) return;
  const idx = modalStack.findIndex(item => item.el === el || item.id === id);
  const wasTop = idx >= 0 && idx === modalStack.length - 1;
  const entry = idx >= 0 ? modalStack[idx] : { id, el, trigger: null };
  if (idx >= 0) modalStack.splice(idx, 1);
  el.hidden = true;
  restoreModalFocus(entry, wasTop);
}

document.addEventListener('keydown', (e) => {
  const entry = topModalEntry();
  if (!entry) {
    if (e.key === 'Escape' && !$('toast').hidden) $('toast').hidden = true;
    return;
  }
  const topId = entry.id;
  const box = entry.el.querySelector('.modal-box');
  if (e.key === 'Escape') {
    e.preventDefault();
    if (topId === 'alert-modal') $('alert-ok').click();
    else if (topId === 'pwd-modal') closePrompt();
    else if (topId === 'vault-edit-modal') closeVaultEdit();
    else if (topId === 'backup-modal') $('backup-cancel').click();
    else if (topId === 'size-confirm-modal') $('size-confirm-cancel').click();
    else if (topId === 'download-history-modal') $('download-history-cancel').click();
    else if (topId === 'browse-modal') closeBrowseModal();
    else closeModal(topId);
    return;
  }
  if (e.key !== 'Tab' || !box) return;
  const focusable = [...box.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])')]
    .filter(el => el.offsetParent !== null && !el.hidden && !el.closest('[hidden]'));
  if (!focusable.length) { e.preventDefault(); box.focus(); return; }
  const first = focusable[0], last = focusable[focusable.length - 1];
  if (!focusable.includes(document.activeElement)) {
    e.preventDefault();
    (e.shiftKey ? last : first).focus();
  } else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
});

// iframe 中 Clipboard API 常被禁用，故回退 textarea
function copyText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text).catch(() => legacyCopy(text));
  }
  return legacyCopy(text);
}
function legacyCopy(text) {
  return new Promise((resolve, reject) => {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.cssText = 'position:fixed;left:-9999px;top:0';
    document.body.appendChild(ta);
    ta.focus(); ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    document.body.removeChild(ta);
    ok ? resolve() : reject(new Error('copy failed'));
  });
}

// —— 职责：密码输入弹窗、显示密码与请求排队 ——
function passwordModeForEndpoint(endpoint) {
  return endpoint && String(endpoint).indexOf('archive') >= 0 ? 'archive' : 'extract';
}
function passwordEncodingValue(encoding) {
  const enc = String(encoding || '').trim().toLowerCase();
  return (!enc || enc === 'auto' || enc === 'utf8' || enc === 'utf-8') ? '' : enc;
}
function passwordEncodingLabel(encoding) {
  const enc = passwordEncodingValue(encoding);
  return enc ? enc.toUpperCase() : 'UTF-8';
}

// 密码框显示/隐藏：切到 text 后浏览器才允许输入法组词（中文密码在 password 类型下常被键盘禁用）。
const passwordImeActive = new WeakSet();
function trackPasswordIme(input) {
  if (!input) return;
  input.addEventListener('compositionstart', () => passwordImeActive.add(input));
  input.addEventListener('compositionend', () => passwordImeActive.delete(input));
}
function passwordImeBlocking(event, input) {
  return !!(event && (event.isComposing || event.keyCode === 229)) || passwordImeActive.has(input);
}
function syncPasswordVisibility(input, button, visible) {
  if (!input || !button) return;
  input.type = visible ? 'text' : 'password';
  button.classList.toggle('active', visible);
  button.setAttribute('aria-pressed', String(visible));
  const label = visible ? '隐藏密码' : '显示密码';
  button.textContent = visible ? '隐藏' : '显示';
  button.title = label;
  button.setAttribute('aria-label', label);
}
function bindPasswordVisibility(input, button) {
  if (!input || !button) return;
  button.onclick = () => {
    const show = input.type === 'password';
    syncPasswordVisibility(input, button, show);
    try {
      input.focus({ preventScroll: true });
      const end = input.value.length;
      input.setSelectionRange(end, end);
    } catch { /* 某些 WebView 不支持 selection */ }
  };
}
trackPasswordIme($('pwd-input'));
trackPasswordIme($('vault-pass'));
trackPasswordIme($('vault-edit-pass'));
trackPasswordIme($('backup-pass'));
bindPasswordVisibility($('pwd-input'), $('pwd-show'));
bindPasswordVisibility($('vault-pass'), $('vault-pass-show'));
bindPasswordVisibility($('vault-edit-pass'), $('vault-edit-pass-show'));
bindPasswordVisibility($('backup-pass'), $('backup-pass-show'));

// 设置页密码框的清除按钮：有内容时显示，点击清空并回到输入框。
function syncPasswordClear(input, button) {
  if (!input || !button) return;
  button.hidden = !input.value;
}
function bindPasswordClear(input, button) {
  if (!input || !button) return;
  input.addEventListener('input', () => syncPasswordClear(input, button));
  button.onclick = () => {
    input.value = '';
    syncPasswordClear(input, button);
    try { input.focus({ preventScroll: true }); } catch { /* ignore */ }
  };
  syncPasswordClear(input, button);
}
bindPasswordClear($('vault-pass'), $('vault-pass-clear'));
bindPasswordClear($('vault-edit-pass'), $('vault-edit-pass-clear'));

// 手输和密码库引用都可以清空。
let pwdClearAllowed = false;
function syncPwdSaveLabel() {
  const wrap = $('pwd-save-label-wrap'), check = $('pwd-save');
  if (!wrap) return;
  const show = !!(check && check.checked && $('pwd-save-wrap') && !$('pwd-save-wrap').hidden);
  wrap.hidden = !show;
}
function syncPwdClear() {
  const clearBtn = $('pwd-clear'), input = $('pwd-input');
  const chosen = $('pwd-saved').value;
  if (clearBtn && input) clearBtn.hidden = !pwdClearAllowed || (!input.value && !chosen);
  $('pwd-save-wrap').hidden = !!chosen;
  syncPwdSaveLabel();
}
function withPassword(payload, pwd, encoding) {
  return Object.assign({}, payload, {
    password: pwd, passwordEncoding: encoding || ''
  });
}

// 密码库选择状态：选定条目后读取密码用于改编码时的组合核对；按序守卫丢弃过期回包。
let pwdSelected = null;
let pwdSelectionSeq = 0;
let pwdEncodingResolve = null;
let pwdOkBusy = false;
function resetPwdSelection() {
  pwdSelectionSeq++;
  pwdSelected = null;
  pwdEncodingResolve = null;
}
function setPwdEncodingValue(encoding) {
  const sel = $('pwd-encoding');
  if (!sel) return;
  const value = passwordEncodingValue(encoding);
  sel.value = [...sel.options].some(o => o.value === value) ? value : '';
}
function ensurePwdSavedOption(item) {
  const sel = $('pwd-saved');
  if (!item || !item.id) return;
  if ([...sel.options].some(o => o.value === item.id)) return;
  const enc = passwordEncodingValue(item.encoding);
  const opt = document.createElement('option');
  opt.value = item.id;
  opt.textContent = (item.label || '未命名') + (enc ? ' · ' + enc.toUpperCase() : '');
  sel.appendChild(opt);
}
function moveSelectedToManual(password) {
  pwdSelectionSeq++;
  pwdSelected = null;
  pwdEncodingResolve = null;
  $('pwd-saved').value = '';
  $('pwd-input').value = password || '';
  syncPwdClear();
}
function selectVaultPassword(id) {
  pwdSelectionSeq++;
  pwdEncodingResolve = null;
  const entry = vault.find(v => v.id === id);
  if (!entry) {
    pwdSelected = null;
    syncPwdClear();
    return;
  }
  setPwdEncodingValue(entry.encoding);
  const selected = { id, encoding: passwordEncodingValue(entry.encoding), password: null };
  selected.ready = api('/api/vault', 'POST', { action: 'reveal', id }).then(r => {
    const pwd = typeof r.password === 'string' ? r.password : '';
    selected.password = pwd;
    if (pwdSelected === selected) {
      $('pwd-input').value = pwd;
      syncPwdClear();
    }
    return pwd;
  });
  selected.ready.catch(() => { /* 改编码需要密码时再提示 */ });
  pwdSelected = selected;
  syncPwdClear();
}

// 手动修改编码：组合仍在库中则切换库条目；不在库中则改为手动输入并把密码移入输入框。
function onPwdEncodingChange() {
  const id = $('pwd-saved').value;
  const selected = pwdSelected && pwdSelected.id === id ? pwdSelected : null;
  if (!selected) return;
  const chosen = $('pwd-encoding').value;
  const seq = ++pwdSelectionSeq;
  const task = (async () => {
    let pwd = selected.password;
    if (!pwd) {
      try { pwd = await selected.ready; }
      catch (e) {
        if (seq === pwdSelectionSeq && pwdSelected === selected) {
          setPwdEncodingValue(selected.encoding);
          toast('读取密码库条目失败: ' + e.message, 'error');
        }
        return;
      }
    }
    if (seq !== pwdSelectionSeq || pwdSelected !== selected) return;
    if (!pwd) {
      setPwdEncodingValue(selected.encoding);
      toast('读取密码库条目失败，请重新选择', 'error');
      return;
    }
    selected.password = pwd;
    if (chosen === selected.encoding) return; // 改回原编码，原条目即对应组合
    let item = null;
    try {
      const r = await api('/api/vault', 'POST', { action: 'match', password: pwd, encoding: chosen });
      item = r.item || null;
    } catch (e) {
      if (seq !== pwdSelectionSeq || pwdSelected !== selected) return;
      moveSelectedToManual(pwd);
      toast('核对密码库失败，已改为手动输入: ' + e.message, 'error');
      return;
    }
    if (seq !== pwdSelectionSeq || pwdSelected !== selected) return;
    if (item && item.id) {
      ensurePwdSavedOption(item);
      pwdSelected = { id: item.id, encoding: passwordEncodingValue(item.encoding || chosen),
        password: pwd, ready: Promise.resolve(pwd) };
      $('pwd-saved').value = item.id;
      $('pwd-input').value = '';
      setPwdEncodingValue(item.encoding || chosen);
      syncPwdClear();
    } else {
      moveSelectedToManual(pwd);
    }
  })().catch(e => {
    if (seq === pwdSelectionSeq && pwdSelected === selected) {
      setPwdEncodingValue(selected.encoding);
      toast('切换密码编码失败: ' + e.message, 'error');
    }
  });
  pwdEncodingResolve = task;
  task.finally(() => { if (pwdEncodingResolve === task) pwdEncodingResolve = null; });
}

// opts.prefill 预填已有密码，opts.canClear 允许清空后确定（回到无密码）
const pwdQueue = createCallbackQueue((item) => {
  const { desc, onOk, mode, onCancel, opts } = item;
  pending = onOk;
  pending._mode = mode || 'extract';
  pending._onCancel = onCancel || null;
  pending._opts = opts || null;
  const archiveMode = pending._mode === 'archive';
  // 「提前设置密码」与「包里要密码」是两件事：前者留空即不带密码，后者必须输入
  const settingPwd = archiveMode || !!(opts && opts.canClear);
  resetPwdSelection();
  syncPasswordVisibility($('pwd-input'), $('pwd-show'), false);
  $('pwd-title').textContent = archiveMode ? '设置压缩密码' : (settingPwd ? '设置解压密码' : '输入密码');
  $('pwd-input').placeholder = archiveMode ? '压缩密码' : '解压密码';
  $('pwd-desc').textContent = desc || (archiveMode ? '留空则不加密。'
    : (settingPwd ? '留空则不使用密码。' : '该压缩包已加密，请输入解压密码。'));
  $('pwd-ok').textContent = archiveMode ? '应用密码' : '使用密码';

  // 复用弹窗时先收起清除键，下面按内容再决定是否显示
  const clearBtn = $('pwd-clear');
  if (clearBtn) clearBtn.hidden = true;
  const prefill = archiveMode ? (archivePwd || '') : ((opts && opts.prefill) || '');
  $('pwd-input').value = typeof prefill === 'string' ? prefill : '';
  clearFieldError($('pwd-input'));
  $('pwd-saved').value = '';
  pwdClearAllowed = !!(archiveMode || (opts && opts.canClear));
  syncPwdClear();
  const pwdEnc = $('pwd-encoding');
  const caps = archiveMode ? capabilities() : null;
  if (pwdEnc) {
    pwdEnc.value = archiveMode ? passwordEncodingValue(archivePwdEnc || '')
      : (prefill ? passwordEncodingValue(sessionPasswordEncoding) : '');
    const encDisabled = archiveMode ? !caps.passwordEncoding : false;
    setMuted(pwdEnc, encDisabled,
      encDisabled ? '非 ZIP 固定使用 UTF-8' : '');
  }
  const pwdEncHint = $('pwd-encoding-hint');
  if (pwdEncHint) {
    pwdEncHint.textContent = !archiveMode
      ? '按打包时的编码选择，常见 GBK / UTF-8。'
      : caps.passwordEncoding
        ? '密码须与创建压缩包时的编码一致。'
        : '非 ZIP 格式固定使用 UTF-8。';
    pwdEncHint.hidden = !!(archiveMode && caps && !caps.passwordEncoding);
  }

  const saveWrap = $('pwd-save-wrap');
  if (saveWrap) {
    saveWrap.hidden = false;
    $('pwd-save').checked = false;
  }
  if ($('pwd-save-label')) $('pwd-save-label').value = '';
  syncPwdSaveLabel();
  // 先开弹窗再拉库，避免网络延迟卡住弹框
  openModal('pwd-modal', '#pwd-input');
  const wrap = $('pwd-saved-wrap'), sel = $('pwd-saved');
  sel.innerHTML = '';
  wrap.hidden = true;
  // 慢响应期间也保留引用，手输或清空后不能重新选中旧密码。
  if (prefill?.vaultId) {
    sel.append(new Option('已选择密码库条目', prefill.vaultId, true, true));
    wrap.hidden = false;
    syncPwdClear();
  }
  loadVault().then(() => {
    // 回调需校验弹框仍属本次请求（可能已关闭/复用）
    if (pending !== onOk || !sel.isConnected) return;
    const retain = sel.value;
    sel.innerHTML = '';
    if (vault.length || retain) {
      const opt0 = document.createElement('option');
      opt0.value = ''; opt0.textContent = '手动输入';
      sel.appendChild(opt0);
      for (const v of vault) {
        const o = document.createElement('option');
        o.value = v.id;
        o.selected = retain === v.id;
        const enc = passwordEncodingValue(v.encoding);
        o.textContent = (v.label || '未命名') + (enc ? ' · ' + enc.toUpperCase() : '');
        sel.appendChild(o);
      }
      if (retain && !sel.value) sel.append(new Option('条目不可用，请重新选择',retain,true,true));
      wrap.hidden = false;
      syncPwdClear();
      if (prefill?.vaultId) selectVaultPassword(prefill.vaultId);
    } else {
      wrap.hidden = true;
    }
  });
});
function askPassword(desc, onOk, mode, onCancel, opts) {
  pwdQueue.push({ desc, onOk, mode, onCancel, opts });
}
function closePrompt() {
  resetPwdSelection();
  syncPasswordVisibility($('pwd-input'), $('pwd-show'), false);
  $('pwd-input').value = '';
  $('pwd-saved').value = '';
  $('pwd-save').checked = false;
  if ($('pwd-save-label')) $('pwd-save-label').value = '';
  syncPwdSaveLabel();
  closeModal('pwd-modal');
  const canceled = pending; pending = null;
  try {
    if (canceled && canceled._onCancel) canceled._onCancel();
  } finally {
    pwdQueue.finish();
  }
}
$('pwd-cancel').onclick = closePrompt;
$('pwd-input').onkeydown = (e) => {
  if (e.key === 'Enter' && !passwordImeBlocking(e, $('pwd-input'))) {
    e.preventDefault();
    $('pwd-ok').click();
  }
};
$('pwd-clear').onclick = () => {
  resetPwdSelection();
  $('pwd-input').value = '';
  $('pwd-saved').value = '';
  syncPwdClear();
  $('pwd-input').focus();
};
$('pwd-input').addEventListener('input', () => {
  pwdSelectionSeq++;
  pwdSelected = null;
  pwdEncodingResolve = null;
  $('pwd-saved').value = '';
  syncPwdClear();
});
$('pwd-input').addEventListener('input', () => {
  if ($('pwd-saved').value && $('pwd-input').value !== (pwdSelected && pwdSelected.password)) moveSelectedToManual($('pwd-input').value);
});
$('pwd-saved').onchange = () => {
  $('pwd-input').value = '';
  const id = $('pwd-saved').value;
  if (!id) {
    resetPwdSelection();
    syncPwdClear();
    return;
  }
  selectVaultPassword(id);
};
$('pwd-encoding').onchange = onPwdEncodingChange;
$('pwd-save').onchange = syncPwdSaveLabel;
$('backup-pass').onkeydown = (e) => {
  if (e.key === 'Enter' && !passwordImeBlocking(e, $('backup-pass'))) {
    e.preventDefault();
    $('backup-ok').click();
  }
};
$('pwd-ok').onclick = async () => {
  if (pwdOkBusy) return;
  const current = pending;
  if (!current) return;
  pwdOkBusy = true;
  try {
    if (pwdEncodingResolve) { try { await pwdEncodingResolve; } catch { /* 已在任务内提示 */ } }
    if (pending !== current) return;
    const ref = $('pwd-saved').value;
    const pwd = ref ? { vaultId: ref } : $('pwd-input').value;
    const canEmpty = current._mode === 'archive'
      || !!(current._opts && current._opts.canClear);
    if (!pwd && !canEmpty) {
      setFieldError($('pwd-input'), '该压缩包已加密，请输入解压密码，或从下方密码库选择一项');
      $('pwd-input').focus();
      toast('请输入密码', 'error');
      return;
    }
    const encoding = $('pwd-encoding') ? $('pwd-encoding').value : '';
    const saveToVault = !!($('pwd-save-wrap') && !$('pwd-save-wrap').hidden && $('pwd-save').checked);
    const vaultLabel = saveToVault
      ? (($('pwd-save-label') ? $('pwd-save-label').value : '').trim() || vaultTimeLabel())
      : '';
    const fn = current;
    resetPwdSelection();
    syncPasswordVisibility($('pwd-input'), $('pwd-show'), false);
    $('pwd-input').value = '';
    $('pwd-saved').value = '';
    $('pwd-save').checked = false;
    if ($('pwd-save-label')) $('pwd-save-label').value = '';
    syncPwdSaveLabel();
    closeModal('pwd-modal'); pending = null;
    try {
      if (fn) fn(pwd, encoding);
      if (saveToVault && pwd && !ref) {
        // 密码库只存文本（UTF-8），弹窗里的压缩包编码不随条目保存。
        savePassword(pwd, vaultLabel).then((r) => {
          if (r && r.existed) toast('该密码已在密码库中');
          else if (r && r.ok) toast('已存入密码库', 'success');
        });
      }
    } finally {
      pwdQueue.finish();
    }
  } finally {
    pwdOkBusy = false;
  }
};

// —— 职责：密码库读取、渲染与增删改 ——
const vaultGuard = createStaleGuard();
function invalidateVault() { vaultGuard.invalidate(); vaultLoaded = false; vaultPromise = null; }

function reloadVault() { invalidateVault(); return loadVault(); }
function loadVault(quiet = false) {
  if (vaultLoaded) return Promise.resolve();
  if (vaultPromise) {
    if (!quiet) vaultPromise.reportError = true;
    return vaultPromise;
  }
  const seq = vaultGuard.next();
  const promise = api('/api/vault', 'POST', { action: 'list' }).then((r) => {
    if (!vaultGuard.isCurrent(seq)) return;
    vault = r.items || [];
    $('vault-count').textContent = vault.length + " / " + (r.capacity || 200);
    renderVault();
    vaultLoaded = true;
    updateFoldSummaries();
  }).catch((e) => {
    if (!vaultGuard.isCurrent(seq)) return;
    vaultLoaded = false;
    if (promise.reportError || !quiet) toast('密码库读取失败: ' + e.message);
  }).finally(() => {
    if (vaultGuard.isCurrent(seq)) vaultPromise = null;
  });
  promise.reportError = !quiet;
  vaultPromise = promise;
  return promise;
}
function maskVaultPasswords() {
  for (const row of document.querySelectorAll('#vault-list .vault-row')) {
    if (row._maskPassword) row._maskPassword();
  }
  for (const pw of document.querySelectorAll('#vault-list .vault-pw')) pw.textContent = '••••••';
}
function renderVault() {
  const box = $('vault-list');
  for (const row of box.querySelectorAll('.vault-row')) row._maskPassword?.();
  box.innerHTML = '';
  if (!vault.length) {
    box.innerHTML = '<p class="muted empty">还没有保存的密码。保存后可在密码弹窗中选用。</p>';
    return;
  }
  const query = $('vault-search').value.trim().toLowerCase();
  let shown = 0;
  for (const v of vault) {
    if (!(v.label || '未命名').toLowerCase().includes(query)) continue;
    shown++;
    const row = document.createElement('div');
    row.className = 'vault-row';
    const name = document.createElement('span');
    name.className = 'vault-name';
    name.textContent = v.label || '未命名';
    const pw = document.createElement('span');
    pw.className = 'vault-pw muted';
    pw.textContent = '••••••';
    const eye = document.createElement('button');
    eye.className = 'ghost'; eye.type = 'button'; eye.textContent = '显示'; eye.title = '显示/隐藏';
    let revealTimer = null, revealToken = 0;
    const hidePassword = () => {
      revealToken++;
      clearTimeout(revealTimer); revealTimer = null;
      pw.textContent = '••••••'; eye.textContent = '显示'; eye.setAttribute('aria-pressed', 'false');
    };
    eye.setAttribute('aria-pressed', 'false');
    eye.setAttribute('aria-label', (v.label || '未命名') + '：显示或隐藏密码');
    eye.onclick = async () => {
      if (eye.disabled) return;
      if (pw.textContent !== '••••••') { hidePassword(); return; }
      const token = ++revealToken;
      eye.disabled = true;
      eye.textContent = '读取中…';
      try {
        const r = await api('/api/vault', 'POST', {action:'reveal', id:v.id});
        if (token !== revealToken || activeTab !== 'settings' || document.hidden || !pw.isConnected) return;
        clearTimeout(revealTimer);
        pw.textContent = r.password;
        eye.textContent = '隐藏';
        eye.setAttribute('aria-pressed', 'true');
        revealTimer = setTimeout(hidePassword, 15000);
      } catch (e) {
        if (token === revealToken) toast('读取密码失败: ' + e.message, 'error');
      } finally {
        // 单个眼睛按钮在请求期间禁用，不会并发新请求；切页/遮罩打断后也要复位按钮。
        eye.disabled = false;
        eye.textContent = pw.textContent === '••••••' ? '显示' : '隐藏';
      }
    };
    row._maskPassword = hidePassword;
    const edit = document.createElement('button');
    edit.className = 'ghost'; edit.textContent = '修改'; edit.title = '修改';
    edit.onclick = () => openVaultEdit(v, edit);
    const del = document.createElement('button');
    del.className = 'ghost danger'; del.textContent = '删除'; del.title = '删除';
    del.onclick = () => showConfirm('删除「' + name.textContent + '」？删除后不可恢复。', async () => {
      try { await api('/api/vault', 'POST', { action: 'delete', id: v.id }); await reloadVault(); toast('已删除', 'success'); }
      catch (e) { toast('删除失败: ' + e.message, 'error'); }
    }, { title: '删除密码', action: '删除', danger: true });
    const main = document.createElement('div');
    main.className = 'vault-main';
    const enc = passwordEncodingValue(v.encoding);
    if (enc) {
      const badge = document.createElement('span');
      badge.className = 'vault-enc';
      badge.textContent = passwordEncodingLabel(v.encoding);
      badge.title = '密码编码 ' + passwordEncodingLabel(v.encoding);
      main.append(name, badge, pw);
    } else {
      main.append(name, pw);
    }
    const actions = document.createElement('div');
    actions.className = 'vault-actions';
    actions.append(eye, edit, del);
    row.append(main, actions);
    box.appendChild(row);
  }
  if (!shown) {
    const empty = document.createElement('p');
    empty.className = 'muted empty';
    empty.textContent = '没有匹配「' + $('vault-search').value.trim() + '」的密码条目';
    box.appendChild(empty);
  }
}

function vaultTimeLabel() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
    ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
}
async function savePassword(password, label, encoding = '') {
  try {
    const payload = { action: 'save', password, label };
    if (encoding) payload.encoding = encoding;
    const r = await api('/api/vault', 'POST', payload);
    await reloadVault();
    return r;
  } catch (e) {
    toast('保存密码失败: ' + e.message, 'error');
    return null;
  }
}
let editingVaultId = null;
async function openVaultEdit(v, trigger) {
  const id = v.id;
  if (trigger?.disabled) return;
  if (trigger) { trigger.disabled = true; trigger.textContent = '读取中…'; }
  try {
    const r = await api('/api/vault', 'POST', {action:'reveal', id});
    if (activeTab !== 'settings' || document.hidden) return;
    editingVaultId = id;
    clearFieldError($('vault-edit-pass'));
    $('vault-edit-pass').value = r.password;
    syncPasswordClear($('vault-edit-pass'), $('vault-edit-pass-clear'));
    $('vault-edit-label').value = v.label || '';
    syncPasswordVisibility($('vault-edit-pass'), $('vault-edit-pass-show'), false);
    openModal('vault-edit-modal', '#vault-edit-pass');
  } catch (e) { toast('读取密码失败: ' + e.message, 'error'); }
  finally {
    if (trigger?.isConnected !== false && trigger) {
      trigger.disabled = false;
      trigger.textContent = '修改';
    }
  }
}
function closeVaultEdit() {
  closeModal('vault-edit-modal');
  editingVaultId = null;
  $('vault-edit-pass').value = '';
  syncPasswordClear($('vault-edit-pass'), $('vault-edit-pass-clear'));
  $('vault-edit-label').value = '';
  syncPasswordVisibility($('vault-edit-pass'), $('vault-edit-pass-show'), false);
}
$('vault-edit-cancel').onclick = closeVaultEdit;
let vaultEditSaving = false;
$('vault-edit-save').onclick = async () => {
  if (vaultEditSaving) return;
  const password = $('vault-edit-pass').value;
  if (!password) { setFieldError($('vault-edit-pass'), '请输入密码'); $('vault-edit-pass').focus(); toast('请输入密码', 'error'); return; }
  if (!editingVaultId) return;
  vaultEditSaving = true;
  $('vault-edit-save').disabled = true;
  $('vault-edit-save').textContent = '保存中…';
  try {
    await api('/api/vault', 'POST', { action: 'update', id: editingVaultId,
      password, label: $('vault-edit-label').value.trim() });
    closeVaultEdit();
    await reloadVault();
    toast('已修改', 'success');
  } catch (e) { toast('修改失败: ' + e.message, 'error'); }
  finally {
    vaultEditSaving = false;
    $('vault-edit-save').disabled = false;
    $('vault-edit-save').textContent = '保存';
  }
};
$('vault-edit-pass').onkeydown = (e) => {
  if (e.key === 'Enter' && !passwordImeBlocking(e, $('vault-edit-pass'))) {
    e.preventDefault();
    $('vault-edit-save').click();
  }
};

let vaultAdding = false;
$('btn-vault-add').onclick = async () => {
  if (vaultAdding) return;
  const pw = $('vault-pass').value;
  if (!pw) { setFieldError($('vault-pass'), '请输入要保存的密码'); $('vault-pass').focus(); toast('请输入密码', 'warning'); return; }
  vaultAdding = true;
  $('btn-vault-add').disabled = true;
  $('btn-vault-add').textContent = '保存中…';
  try {
    if (await savePassword(pw, $('vault-label').value.trim() || vaultTimeLabel())) {
      toast('已保存到密码库', 'success');
      $('vault-pass').value = '';
      syncPasswordClear($('vault-pass'), $('vault-pass-clear'));
      $('vault-label').value = '';
      syncPasswordVisibility($('vault-pass'), $('vault-pass-show'), false);
    }
  } finally {
    vaultAdding = false;
    $('btn-vault-add').disabled = false;
    $('btn-vault-add').textContent = '保存';
  }
};
$('vault-pass').onkeydown = (e) => {
  if (e.key === 'Enter' && !passwordImeBlocking(e, $('vault-pass'))) {
    e.preventDefault();
    $('btn-vault-add').click();
  }
};

$('vault-search').oninput = (() => {
  let t = null;
  return () => { clearTimeout(t); t = setTimeout(renderVault, 150); };
})();
document.addEventListener('visibilitychange', () => { if (document.hidden) maskVaultPasswords(); });

// 备份只在浏览器中加解密。文件中保留格式版本、盐及随机 IV。
let vaultBackupBusy = false;
async function vaultBackup(file) {
  if (vaultBackupBusy) return;
  if (!window.crypto?.subtle) return toast('请通过 HTTPS 使用加密备份', 'warning');
  if (!file && !vault.length) return toast('密码库为空', 'info');
  if (file && file.size > 4 * 1024 * 1024) return toast('备份文件过大（上限 4 MB）', 'warning');
  const password = await backupPassphrase(!file);
  if (!password) return;
  vaultBackupBusy = true;
  const exportBtn = $('vault-export'), importBtn = $('vault-import');
  exportBtn.disabled = true; importBtn.disabled = true;
  exportBtn.textContent = file ? '导出' : '正在导出…';
  importBtn.textContent = file ? '正在导入…' : '导入';
  const utf = new TextEncoder();
  const encode = bytes => {
    let s = '';
    for (const b of new Uint8Array(bytes)) s += String.fromCharCode(b);
    return btoa(s);
  };
  const decode = text => Uint8Array.from(atob(text), c => c.charCodeAt(0));
  try {
    const backup = file ? JSON.parse(await file.text()) : null;
    if (file && backup?.format !== 'YuZip-1') throw Error('备份格式不匹配');
    const salt = file ? decode(backup.salt) : crypto.getRandomValues(new Uint8Array(16));
    const iv = file ? decode(backup.iv) : crypto.getRandomValues(new Uint8Array(12));
    const base = await crypto.subtle.importKey('raw', utf.encode(password), 'PBKDF2', false, ['deriveKey']);
    const key = await crypto.subtle.deriveKey({name:'PBKDF2', salt, iterations:600000, hash:'SHA-256'},
      base, {name:'AES-GCM', length:256}, false, ['encrypt','decrypt']);
    const params = {name:'AES-GCM', iv};
    if (file) {
      const data = await crypto.subtle.decrypt(params, key, decode(backup.data));
      const items = JSON.parse(new TextDecoder().decode(data));
      if (!Array.isArray(items)) throw Error('备份内容格式不正确');
      if (!(await confirmDialog('合并导入 ' + items.length + ' 条记录？相同密码与编码保留当前备注。',
        { title: '导入密码库', action: '导入' }))) return;
      await api('/api/vault','POST',{action:'import',items});
      await reloadVault();
      toast('导入完成', 'success');
    } else {
      const items = [];
      for (const v of vault) {
        const r = await api('/api/vault','POST',{action:'reveal',id:v.id});
        items.push({label:v.label,password:r.password,encoding:v.encoding});
      }
      const data = await crypto.subtle.encrypt(params,key,utf.encode(JSON.stringify(items)));
      const blob = new Blob([JSON.stringify({format:'YuZip-1',salt:encode(salt),iv:encode(iv),data:encode(data)})]);
      const a = document.createElement('a');
      const blobUrl = URL.createObjectURL(blob);
      a.href = blobUrl; a.download = 'YuZip-vault.json';
      document.body.appendChild(a);
      try { a.click(); } finally { a.remove(); }
      setTimeout(() => URL.revokeObjectURL(blobUrl), 30000);
      toast('密码库备份已导出', 'success');
    }
  } catch(e) { toast('备份操作失败，请核对密码和文件。' + e.message, 'error'); }
  finally {
    vaultBackupBusy = false;
    exportBtn.disabled = false; importBtn.disabled = false;
    exportBtn.textContent = '导出'; importBtn.textContent = '导入';
  }
}
let backupResolve = null;
function settleBackup(ok) {
  if (!backupResolve) return;
  const input = $('backup-pass');
  const value = ok ? input.value : '';
  clearFieldError(input);
  if (ok && value.length < 10) {
    setFieldError(input, '备份密码至少需要 10 个字符');
    toast('备份密码至少 10 个字符', 'warning');
    input.focus();
    return;
  }
  closeModal('backup-modal');
  input.value = '';
  syncPasswordVisibility(input, $('backup-pass-show'), false);
  const resolve = backupResolve;
  backupResolve = null;
  resolve(value);
}
$('backup-ok').onclick = () => settleBackup(true);
$('backup-cancel').onclick = () => settleBackup(false);
function backupPassphrase(saving) {
  return new Promise(resolve => {
    if (backupResolve) { const prev = backupResolve; backupResolve = null; prev(''); }
    backupResolve = resolve;
    $('backup-title').textContent = saving ? '设置备份密码' : '输入备份密码';
    $('backup-hint').textContent = saving ? '至少 10 个字符，请妥善保存。' : '请输入导出密码库时设置的备份密码。';
    $('backup-ok').textContent = saving ? '导出密码库' : '导入密码库';
    const input = $('backup-pass');
    input.value = '';
    input.placeholder = saving ? '至少 10 个字符' : '备份密码';
    syncPasswordVisibility(input, $('backup-pass-show'), false);
    openModal('backup-modal', '#backup-pass');
  });
}
$('vault-export').onclick = () => vaultBackup();
$('vault-import').onclick = () => $('vault-file').click();
$('vault-file').onchange = e => {
  const file = e.target.files[0];
  if (file) vaultBackup(file);
  e.target.value = '';
};

// —— 职责：配置加载、URL 初始化、alert/confirm 对话框 ——
function setMuted(control, disabled, title) {
  control.disabled = disabled;
  const wrap = control.parentElement;
  if (wrap) wrap.classList.toggle('is-muted', disabled);
  control.title = title || '';
}


// 格式控件初始化期间和旧后端缺少能力字段时使用，与 archive_format_capabilities 同构。
// 正常路径由后端单点下发 archiveCapabilities（与 do_archive 实际分支保持一致）。
const FALLBACK_FORMATS = ['7z', 'zip', 'tar', 'tar.gz', 'tar.bz2', 'tar.xz', 'tar.zst', 'gz', 'bz2', 'xz'];
const FALLBACK_ZIP_LIKE = ['zip', 'jar', 'whl', 'apk', 'epub', 'docx', 'xlsx', 'pptx', 'odt', 'ods', 'odp'];
function fallbackArchiveCapabilities() {
  const volumeOk = ['7z', ...FALLBACK_ZIP_LIKE,
    'tar.gz', 'tgz', 'tar.bz2', 'tbz2', 'tar.xz', 'txz'];
  const caps = {};
  for (const f of FALLBACK_FORMATS) {
    caps[f] = {
      volume: volumeOk.includes(f),
      archiveCodepage: FALLBACK_ZIP_LIKE.includes(f),
      password: f === '7z' || f === 'zip',
      passwordEncoding: f === 'zip',
    };
  }
  return caps;
}
const fallbackCapabilities = fallbackArchiveCapabilities();

function applyConfig(config) {
  if (!config?.settings || typeof config.settings !== 'object' ||
      !config.codepages?.length || !config.formats?.length || !Array.isArray(config.extractOnly)) {
    throw Error('当前账号配置不完整');
  }
  cfg = config;
  // 保留已推断代码页，避免重建下拉时冲掉
  const guessed = $('codepage') ? $('codepage').value : '';
  const buildCodepages = (sel) => {
    if (!sel) return;
    sel.innerHTML = '';
    for (const c of cfg.codepages) {
      const o = document.createElement('option'); o.value = c.value; o.textContent = c.label; sel.appendChild(o);
    }
  };
  buildCodepages($('codepage'));
  buildCodepages($('archive-codepage'));
  buildCodepages($('pwd-encoding'));
  if (guessed && $('codepage')) $('codepage').value = guessed;
  const fmt = $('archive-fmt'); fmt.innerHTML = '';
  for (const f of cfg.formats) {
    const o = document.createElement('option'); o.value = f; o.textContent = f; fmt.appendChild(o);
  }
  $('archive-fmt').title = '仅解压：' + cfg.extractOnly.join(', ');
  
  applyVolumePreset();
  syncArchiveFormatOptions();
}

async function initFromUrl() {
  const p = startupPath;
  if (!p || extractSelection().length || activeTab !== 'extract') return;
  // 先申请再读取文件统计。等待时若用户改选，不启动来源于旧链接的任务。
  if (cfg?.canRequestAccess) {
    const seq = listGuard.next();
    if (!await ensureAccess({files:[p]}) || !listGuard.isCurrent(seq) || startupPath !== p ||
        extractSelection().length || $('panel-extract').hidden) return;
  }
  // 只进 chip，输入框留空，避免把长路径摊在界面上
  addExtractPicked([p]);
  showTab('extract');
  invalidateListing();   // 同步已选文件 chip 与入口按钮
  $('path-hint').dataset.source = 'file-manager';  // 文件管理器来源标记（invalidate 之后）
  syncExtractMode();
  if (cfg.settings.autoStartFromOpen === true) setAutoStartPending(p);
  doList();
}



$('btn-set-password').onclick = () => {
  const currentPath = currentExtractPath();
  askPassword('',
    (pwd, encoding) => {
      if (!pwd) {
        const had = !!sessionPassword;
        clearSessionPassword();
        if (had) toast('已清除密码');
        return;
      }
      setSessionPassword(pwd, encoding, currentPath);
      toast('密码已设置');
    }, 'extract', null, { prefill: sessionPassword, canClear: true });
};
function updatePasswordButton() {
  const btn = $('btn-set-password');
  if (!btn) return;
  btn.textContent = sessionPassword ? '已设置（点此修改）' : '设置密码…';
  btn.classList.toggle('is-set', !!sessionPassword);
}

// 多条提示排队，避免后一条覆盖前一条的回调
let alertOnClose = null;
const alertQueue = createCallbackQueue((item) => {
  $('alert-title').textContent = item.title || '提示';
  $('alert-message').textContent = item.message || '';
  alertOnClose = item.onClose || null;
  openModal('alert-modal', '#alert-ok');
});
function showAlert(title, message, onClose) {
  alertQueue.push({ title, message, onClose });
}
$('alert-ok').onclick = () => {
  closeModal('alert-modal');
  const cb = alertOnClose; alertOnClose = null;
  try { if (cb) cb(); } finally { alertQueue.finish(); }
};

// 按到达顺序排队，避免后到者覆盖回调导致串任务
const confirmQueue = createCallbackQueue((item) => {
  $('size-confirm-title').textContent = item.title;
  const ok = $('size-confirm-ok');
  ok.textContent = item.action;
  ok.classList.toggle('primary', !item.danger);
  ok.classList.toggle('primary-danger', !!item.danger);
  $('size-confirm-cancel').textContent = item.cancel;
  $('size-confirm-message').textContent = item.message;
  const hint = $('size-confirm-hint');
  hint.textContent = item.hint;
  hint.hidden = !item.hint;
  openModal('size-confirm-modal', item.danger ? '#size-confirm-cancel' : '#size-confirm-ok');
});
function showConfirm(message, onOk, {
  title = '确认操作', action = '确认', cancel = '取消', hint = '', onCancel = null, danger = false
} = {}) {
  confirmQueue.push({ title, action, cancel, hint, message: message || '', onOk, onCancel, danger });
}
// 需要顺序流程时 await 的确认框；确认返回 true，取消/关闭返回 false。
function confirmDialog(message, opts = {}) {
  return new Promise(resolve => {
    const { onCancel, ...rest } = opts;
    showConfirm(message, () => resolve(true), {
      ...rest,
      onCancel: () => { if (onCancel) onCancel(); resolve(false); },
    });
  });
}

function settleConfirm(which) {
  const cur = confirmQueue.current;
  closeModal('size-confirm-modal');
  // 回调无论是否抛错都要推进队列，否则后续任务永远等不到确认
  try {
    if (cur && cur[which]) cur[which]();
  } finally {
    confirmQueue.finish();
  }
}

$('size-confirm-ok').onclick = () => settleConfirm('onOk');
$('size-confirm-cancel').onclick = () => settleConfirm('onCancel');

// —— 职责：可选功能设置、自动开始解压提示、后台任务回连 ——
let autoStartPendingPath = null;

function setAutoStartPending(path) {
  autoStartPendingPath = String(path || '').trim() || null;
}
function clearAutoStartPending() {
  autoStartPendingPath = null;
}
function consumeAutoStartAfterList(path, result) {
  const wanted = autoStartPendingPath;
  if (!wanted || wanted !== String(path || '').trim()) return;
  autoStartPendingPath = null;
  // 仅凭扩展名尝试打开时只预览，消费掉标记，避免重新列目录时误启动。
  if (result.fromSuffix || !result.entries.length || !cfg?.settings?.autoStartFromOpen) return;
  if (listing === result && currentExtractPath() === wanted) startExtractNow(true);
}

const SETTING_DEFAULTS = {
  autoPassword: false,
  passwordOrder: 'smart',
  batchPassword: false,
  nestedBudgetMiB: 0,
  protectResources: false,
  pairVolumes: false,
  autoPasswordCache: true,
  autoPasswordCacheTtl: 60,
  autoStartFromOpen: false,
  recursiveExtract: false,
  detectHiddenArchives: false,
  recursiveDepth: 3,
  recursiveLimit: 200,
  cleanupNested: true,
  keepHiddenCarriers: false,
  deleteOriginal: false,
};
function currentSettings() {
  return Object.assign({}, SETTING_DEFAULTS, (cfg && cfg.settings) || {});
}
function syncFeatureOptionState() {
  const autoPwd = $('set-auto-password') && $('set-auto-password').checked;
  const cacheOptions = $('auto-password-cache-options');
  if (cacheOptions) cacheOptions.hidden = !autoPwd;
  const recEl = $('set-recursive');
  const recursive = !!(recEl && recEl.checked);
  const recursiveOptions = $('recursive-options');
  if (recursiveOptions) recursiveOptions.hidden = !recursive;
  for (const id of ['set-hidden-archives', 'set-recursive-depth', 'set-recursive-limit', 'set-nested-budget',
    'set-protect-resources', 'set-pair-volumes', 'set-cleanup-nested']) {
    const el = $(id);
    if (el) setMuted(el, !recursive, recursive ? '' : '开启「自动解压内层压缩包」后可调');
  }
  const archEl = $('set-hidden-archives');
  const showCarriers = recursive && !!(archEl && archEl.checked);
  const carriers = $('hidden-carrier-options');
  if (carriers) carriers.hidden = !showCarriers;
  const cleanEl = $('set-cleanup-nested');
  const cleanup = !!(cleanEl && cleanEl.checked);
  const keepMuted = !showCarriers || !cleanup;
  setMuted($('set-keep-carriers'), keepMuted, keepMuted
    ? (showCarriers ? '开启「解压成功后删除中间压缩包」后可调' : '开启「自动解压内层压缩包」和「识别并解压隐藏压缩包」后可调') : '');
}
function renderSettingsForm() {
  const s = currentSettings();
  const setChecked = (id, value) => { const el = $(id); if (el) el.checked = !!value; };
  setChecked('set-auto-password', s.autoPassword);
  setChecked('set-batch-password', s.batchPassword);
  setChecked('set-protect-resources', s.protectResources);
  setChecked('set-pair-volumes', s.pairVolumes);
  $('set-password-order').value = s.passwordOrder;
  const budget = $('set-nested-budget');
  budget.value = budget.defaultValue = s.nestedBudgetMiB;
  setChecked('set-auto-password-cache', s.autoPasswordCache);
  setChecked('set-auto-start', s.autoStartFromOpen);
  setChecked('set-recursive', s.recursiveExtract);
  setChecked('set-hidden-archives', s.detectHiddenArchives);
  setChecked('set-cleanup-nested', s.cleanupNested);
  setChecked('set-keep-carriers', s.keepHiddenCarriers);
  setChecked('set-delete-original', s.deleteOriginal);
  const cacheTtl = $('set-auto-password-cache-ttl');
  if (cacheTtl) {
    const val = String(Math.max(1, Math.min(1440, Number(s.autoPasswordCacheTtl) || 60)));
    if (![...cacheTtl.options].some(o => o.value === val)) {
      const opt = document.createElement('option');
      opt.value = val; opt.textContent = val + ' 分钟';
      cacheTtl.appendChild(opt);
    }
    cacheTtl.value = val;
  }
  const limit = $('set-recursive-limit');
  if (limit) limit.value = limit.defaultValue = s.recursiveLimit;
  const depth = $('set-recursive-depth');
  if (depth) {
    const val = String(Math.max(1, Math.min(8, Number(s.recursiveDepth) || 3)));
    if ([...depth.options].some(o => o.value === val)) depth.value = val;
  }
  syncFeatureOptionState();
}
function collectSettingsPatch() {
  return {
    batchPassword: $('set-batch-password').checked,
    passwordOrder: $('set-password-order').value,
    nestedBudgetMiB: $('set-nested-budget').valueAsNumber,
    protectResources: $('set-protect-resources').checked,
    pairVolumes: $('set-pair-volumes').checked,
    autoPassword: !!($('set-auto-password') && $('set-auto-password').checked),
    autoPasswordCache: !!($('set-auto-password-cache') && $('set-auto-password-cache').checked),
    autoPasswordCacheTtl: Number($('set-auto-password-cache-ttl') && $('set-auto-password-cache-ttl').value) || 60,
    autoStartFromOpen: !!($('set-auto-start') && $('set-auto-start').checked),
    recursiveExtract: !!($('set-recursive') && $('set-recursive').checked),
    detectHiddenArchives: $('set-hidden-archives').checked,
    recursiveDepth: Number($('set-recursive-depth') && $('set-recursive-depth').value) || 3,
    recursiveLimit: $('set-recursive-limit').valueAsNumber,
    cleanupNested: !!($('set-cleanup-nested') && $('set-cleanup-nested').checked),
    keepHiddenCarriers: $('set-keep-carriers').checked,
    deleteOriginal: !!($('set-delete-original') && $('set-delete-original').checked),
  };
}
// 串行保存，避免连续快速修改时请求乱序覆盖最终状态。
let settingsSaveChain = Promise.resolve();
let latestSettingsPatch;
async function saveFeatureSettings(patch) {
  $('save-state').textContent = '正在保存…';
  try {
    const r = await api('/api/settings', 'POST', patch);
    cfg = cfg || {};
    if (r && r.settings) cfg.settings = r.settings;
    else cfg.settings = patch;
    if (latestSettingsPatch === patch) {
      saveRetry('features');
      $('save-state').textContent = '已保存';
      updateFoldSummaries();
      resetOnceOptions(true);
    }
  } catch (e) {
    if (latestSettingsPatch === patch) {
      renderSettingsForm();
      $('save-state').textContent = '未保存（可用顶部重试按钮恢复）';
      saveRetry('features', '功能设置', () => {
        if (patch !== latestSettingsPatch) return Promise.resolve();
        settingsSaveChain = settingsSaveChain.then(() => saveFeatureSettings(patch)).then(() => {
          if (patch === latestSettingsPatch) renderSettingsForm();
        });
        return settingsSaveChain;
      });
      toast('保存设置失败: ' + e.message, 'error');
    }
  }
}
function onSettingsChanged() {
  syncFeatureOptionState();
  const limit = $('set-recursive-limit');
  if (!limit.validity.valid) {
    limit.value = limit.defaultValue;
    toast('内层压缩包数量需为 ' + limit.min + ' 到 ' + limit.max + ' 之间的整数，已恢复原值', 'warning');
    return;
  }
  // 在事件发生时读取表单，避免等待上一次请求时把尚未输完的数字一并提交。
  const budget = $('set-nested-budget');
  if (!budget.validity.valid) {
    budget.value = budget.defaultValue;
    toast('累计展开上限应为 0–1048576 MiB 的整数，已恢复原值', 'warning');
    return;
  }
  budget.defaultValue = budget.value;
  const patch = collectSettingsPatch();
  latestSettingsPatch = patch;
  limit.defaultValue = limit.value;
  settingsSaveChain = settingsSaveChain.then(() => saveFeatureSettings(patch));
}

async function resumeBackgroundJobs() {
  // 重新打开页面时接回后台仍在运行的任务：显示角标、恢复进度轮询。
  try {
    const jobs = await refreshTasks();
    if (!jobs) return;
    const active = jobs.filter(j => !j.done || j.state === 'settling');
    if (!active.length) return;
    startMonitor(true);
    const openedPath = currentExtractPath();
    if (!startupPath && !openedPath && activeTab === 'extract') showTab('tasks');
    toast('已连接后台任务：' + active.length + ' 个运行中');
  } catch (e) { /* 连接不上时由任务页现有提示处理 */ }
}

// 设置项改动即自动保存，无需手动点保存；新任务提交时固定快照，不影响已提交任务。
for (const el of document.querySelectorAll('#panel-settings .settings-list input, #panel-settings .settings-list select')) {
  el.addEventListener('change', onSettingsChanged);
  if (el.type === 'number') {
    el.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.isComposing) el.blur(); });
  }
}

// —— 职责：飞牛当前账号的目录授权、撤销与选择器联动 ——
let grantRoots = [];
let grantAvailable = false;
let grantBusy = false;
let grantRefresh = null;
let sharedAvailable = false;
const coversDirectory = (root, path) => path === root || path.startsWith(root + '/');
const grantHelp = '请在飞牛中打开雨压缩，或在应用中心管理目录权限。';

function updateGrantControls() {
  $('grant-add').disabled = grantBusy || !grantAvailable;
  $('grant-shared').disabled = grantBusy || !sharedAvailable;
  $('grant-path').disabled = grantBusy || !(grantAvailable || sharedAvailable);
  $('grant-refresh').disabled = grantBusy;
  for (const b of $('grant-list').querySelectorAll('button')) b.disabled = grantBusy;
}

function renderAuthorizations(result) {
  const items = result.items || [];
  grantRoots = [...new Set(items.map(item => item.path))];
  grantAvailable = !!result.available && !app.isStandaloneWeb;
  sharedAvailable = result.admin && result.sharedAvailable && !app.isStandaloneWeb;
  $('grant-shared').hidden = !sharedAvailable;
  const list = $('grant-list');
  list.replaceChildren();
  $('grant-count').textContent = result.available ? grantRoots.length + ' 个已授权目录' :
    (items.length ? items.length + ' 个应用授权目录' : '个人授权不可用');
  const status = $('grant-status');
  status.textContent = grantAvailable ? (items.length ? '' : '暂无已授权目录') :
    [result.message, grantHelp].filter(Boolean).join('。');
  for (const {path, personal} of items) {
    const row = document.createElement('li');
    const text = document.createElement('div');
    const note = document.createElement('small');
    note.textContent = personal ? '个人授权' : result.sharedAvailable ? '共享授权' : '应用授权 · 在飞牛应用中心管理';
    text.append(path, note);
    row.append(text);
    if (personal || sharedAvailable) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'ghost danger';
      button.textContent = '撤销';
      button.setAttribute('aria-label', (personal ? '撤销授权 ' : '撤销共享授权 ') + path);
      button.onclick = () => showConfirm(
        (personal ? '撤销这项个人授权？若上级目录或应用仍有授权，此目录仍可访问。' :
          '撤销这项共享授权将影响所有使用雨压缩的账号。') + '不会删除文件。\n' + path,
        () => withGrantControls(() => readAuthorizations(path, !personal)),
        { title: personal ? '撤销个人授权' : '撤销共享授权', action: '撤销授权', danger: true });
      row.append(button);
    }
    list.append(row);
  }
  updateGrantControls();
  updateFoldSummaries();
}

function fetchAuthorizations(revoke, shared = false) {
  const body = revoke ? {action:shared ? 'revoke-shared' : 'revoke', path:revoke} : {action:'list'};
  return api('/api/authorizations', 'POST', body);
}

// 切页、刷新和内置浏览器可以共用一次只读查询。等待时保留本页已确认的权限和输入焦点。
function loadAuthorizations(quiet = false) {
  if (grantBusy) return grantRefresh;
  if (grantRefresh) {
    if (!quiet) grantRefresh.reportError = true;
    return grantRefresh;
  }
  const refresh = fetchAuthorizations().then(result => {
    if (grantRefresh === refresh) renderAuthorizations(result);
  }).catch(e => {
    if (grantRefresh === refresh && (refresh.reportError || !quiet)) showGrantError(e);
  }).finally(() => {
    if (grantRefresh === refresh) grantRefresh = null;
  });
  refresh.reportError = !quiet;
  grantRefresh = refresh;
  return refresh;
}

// 实际授权、撤销和文件操作必须重新向网关核实，不能复用切页时的快照。
async function readAuthorizations(revoke, shared) {
  const result = await fetchAuthorizations(revoke, shared);
  renderAuthorizations(result);
  if (revoke) {
    for (let i = browseRecent.length - 1; i >= 0; i--) {
      if (coversDirectory(revoke, browseRecent[i])) browseRecent.splice(i, 1);
    }
    cfg.browseRoots = (cfg.browseRoots || []).filter(r => !coversDirectory(revoke, r.path));
    toast(shared ? '已撤销共享授权' : '已撤销个人授权');
  }
  return result;
}

function showGrantError(e) {
  if (!authorizationCancelled(e) && pickerCancelled(e)) return;
  const message = grantUnavailable(e) ? grantHelp :
    authorizationCancelled(e) ? authorizationFailure(e).message :
      e.msg || e.message || '未能完成授权，请刷新列表后重试';
  $('grant-status').textContent = message;
  if (/本次保留原包/.test(message)) showAlert('无法删除原始压缩包', message);
  else toast(message, authorizationCancelled(e) ? 'warning' : 'error');
}

async function withGrantControls(work) {
  if (grantBusy) { toast('正在处理目录授权，请稍后重试', 'info'); return false; }
  grantRefresh = null; // 作废在途的只读查询，迟到的结果或错误不能覆盖本次操作。
  grantBusy = true;
  updateGrantControls();
  try {
    return await work();
  } catch (e) {
    showGrantError(e);
    return false;
  } finally {
    grantBusy = false;
    updateGrantControls();
  }
}

function grantPath(path) {
  if (typeof path !== 'string' || !/^\/vol\d+\/.+/.test(path) ||
      /\/\.{1,2}(\/|$)|\/\/|[\r\n\0]/.test(path)) {
    throw Error('请选择有效的飞牛路径，不能直接申请整个存储卷');
  }
  return path.replace(/\/+$/, '');
}
const parentPath = path => path.slice(0, path.lastIndexOf('/'));
const covered = path => grantRoots.some(root => coversDirectory(root, path));
const grantUnavailable = e => /not supported|unsupported|is not a function|requires appApi|未实现|不支持此接口|方法不存在/i.test(e?.message || e?.msg || '');

function grantResult(res) {
  if (res?.code != null && res.code !== 0) throw res;
  const data = res?.data;
  if (Array.isArray(data)) return data.map(grantPath);
  return []; // 关闭和取消都不应触发旧选择器
}

// 授权被拒绝/取消是操作失败而非普通选择器取消，不能静默吞掉提示。
function authorizationFailure(res, fallback = '未获得授权，已取消授权') {
  const raw = res && (res.msg || res.message);
  const text = typeof raw === 'string' ? raw.trim() : '';
  const generic = !text || /^(cancel+ed?|abort(ed)?|deny|denied|拒绝|取消|用户取消|用户取消授权)$/i.test(text);
  const err = new Error(generic ? fallback : text);
  err.authDenied = true;
  if (res && res.code != null) err.code = res.code;
  return err;
}
async function requestPath(path, shared = false) {
  const method = shared ? 'authorizeSharedFile' : 'authorizeUserFile';
  if (typeof app[method] !== 'function') throw Error(grantHelp);
  const target = grantPath(path);
  let res;
  try {
    res = await app[method](target);
  } catch (e) {
    if (e?.code === 1000701) throw e;  // 新目录不存在，留给调用方回退父目录
    throw authorizationFailure(e);
  }
  if (res?.code != null && res.code !== 0) throw authorizationFailure(res);
  // 兼容返回布尔值的旧桥及返回路径数组的新宿主，最终以服务端复核为准。
  const paths = grantResult(res);
  if (res?.data !== true && !paths.includes(target)) throw authorizationFailure(res);
}

async function addGrant(shared) {
  const field = $('grant-path');
  const input = field.value.trim();
  let paths;
  if (input) {
    let path;
    try { path = grantPath(input); }
    catch (e) {
      setFieldError(field, e.message);
      throw e;
    }
    clearFieldError(field);
    await requestPath(path, shared);
    paths = [path];
  } else {
    const opts = {title:shared ? '选择共享授权目录' : '选择个人授权目录', okText:'选择并授权'};
    if (shared) paths = grantResult(await app.pickSharedFile(opts));
    else {
      try { paths = grantResult(await app.pickUserFile({...opts, directory:true, multiple:false})); }
      catch (e) {
        if (pickerCancelled(e) || !grantUnavailable(e) || typeof app.pickFile !== 'function') throw e;
        paths = (await app.pickFile({directory:true, multiple:false}) || []).map(grantPath);
        if (paths.length) await requestPath(paths[0]);
      }
    }
  }
  if (!paths.length) return;
  const result = await readAuthorizations();
  if (!paths.every(p => result.items.some(i => i.personal === !shared && coversDirectory(i.path, p)))) {
    throw Error('未确认目录授权。请确认输入的是文件夹，或刷新列表核对');
  }
  field.value = '';
  clearFieldError(field);
  toast('已更新目录授权', 'success');
}
$('grant-refresh').onclick = () => loadAuthorizations();
$('grant-add').onclick = () => withGrantControls(() => addGrant(false));
$('grant-shared').onclick = () => withGrantControls(() => addGrant(true));
$('grant-path').onkeydown = (e) => {
  if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    const primary = $('grant-add'), shared = $('grant-shared');
    if (!primary.disabled) primary.click();
    else if (!shared.disabled) shared.click();
  }
};

async function verifyPaths(paths, action = 'verify') {
  const files = new Set();
  for (let i = 0; i < paths.length; i += 200) {
    const r = await api('/api/authorizations','POST',{action, paths:paths.slice(i,i+200)});
    for (const path of r.files || []) files.add(path);
  }
  return files;
}

// files 是确定的归档文件，sources 可以混合文件与文件夹。先处理必要目录，避免多次询问。
async function ensureAccess({files = [], sources = [], dirs = [], picked = false, legacy = false,
                             remove = false, output = '', exactDirs = false}) {
  if (!cfg?.canRequestAccess || app.isStandaloneWeb) return true;
  return withGrantControls(async () => {
    const result = await readAuthorizations();
    const roots = new Set(dirs.map(grantPath));
    const inputs = [...new Set([...files, ...sources].map(grantPath))];
    const fileInputs = new Set(files.map(grantPath));
    const sourceInputs = new Set(sources.map(grantPath));
    if (output) {
      const path = grantPath(output);
      if (!covered(path)) roots.add(output.endsWith('/') ? path : parentPath(path));
    }
    for (const p of fileInputs) {
      const parent = parentPath(p);
      if (legacy || remove || looksLikeSplitVolume(p) || /\.(r|z)\d{2,}$/i.test(p)) roots.add(parent);
    }
    // 手输压缩来源可能是文件，也可能是带点的目录。默认输出位于首个来源的父目录，
    // 先把来源与输出的授权合并，避免先申请单文件又补申请其父目录。
    const inputTarget = p => {
      const parent = parentPath(p);
      if (sourceInputs.has(p) && !fileInputs.has(p)) {
        const stat = sourceStats[p];
        if (/^\/vol\d+$/.test(parent) || (stat?.dir && !stat.error)) return p;
      }
      if (!parent || /^\/vol\d+$/.test(parent))
        throw Error('不能自动申请整个存储卷，请先在设置中管理目录授权');
      return parent;
    };
    let changed = false;
    const obtain = async (path, newDirectory = false) => {
      if (!result.available) throw Error(grantHelp);
      try { await requestPath(path); }
      catch (e) {
        // 新目录不存在时仅尝试其直接父目录，不能扩大到整个卷。
        if (!newDirectory || e?.code !== 1000701) throw e;
        await requestPath(parentPath(path));
      }
      changed = true;
    };
    const sync = async () => {
      if (changed) { changed = false; await readAuthorizations(); }
    };
    try {
      const missing = inputs.filter(p => !covered(p) && ![...roots].some(r => coversDirectory(r,p)));
      const verified = await verifyPaths(missing, picked ? 'verify' : 'check-files');
      const pending = missing.filter(p => !verified.has(p));
      const targets = [...new Set([...roots, ...pending.map(inputTarget)])].sort((a,b)=>a.length-b.length);
      const requested = [];
      for (const path of targets) {
        if (covered(path) || requested.some(root => coversDirectory(root,path))) continue;
        if (picked && dirs.includes(path) && !exactDirs) throw Error('飞牛未确认目录授权，请刷新列表核对');
        await obtain(path, !exactDirs && roots.has(path) && (dirs.includes(path) || !!output));
        requested.push(path);
      }
      await sync();
      if (![...roots].every(covered)) throw Error('未确认目标目录授权，请在设置中核对');
      const exact = pending.filter(p => !covered(p) && sourceInputs.has(p) && inputTarget(p) === p);
      const confirmed = await verifyPaths(exact);
      if (!pending.every(p => covered(p) || confirmed.has(p)))
        throw Error('未确认文件或所在目录授权，请在设置中核对');
      if (remove) await verifyPaths(files, 'check-delete');
      return true;
    } finally { await sync(); }
  });
}

async function ensureExtractAccess(paths, dest, remove) {
  return ensureAccess({files:paths, dirs:dest ? [dest] : paths.map(parentPath), remove});
}

// —— 职责：列目录与日志/大小格式化 ——
let listingBusy = false;
let listAbort = null;
function setOpenError(message = '') {
  const el = $('open-error');
  if (!el) return;
  el.textContent = message;
  el.hidden = !message;
}
function invalidateListing() {
  // 手动改路径视为脱离文件管理器来源，清掉来源标记让提示回到通用文案
  listGuard.invalidate();
  if (listAbort) { listAbort.abort?.(); listAbort = null; }
  listingBusy = false;
  setOpenError('');
  clearAutoStartPending();
  const hint = $('path-hint');
  if (hint && hint.dataset.source) delete hint.dataset.source;
  
  if (sessionPassword && sessionPasswordPath
      && !extractSelection().includes(sessionPasswordPath)) {
    clearSessionPassword();
  }
  if (listing) { listing = null; renderListing(); }
  
  renderExtractChips();
  if (typeof resetOnceOptions === 'function') resetOnceOptions();
}


async function doList(password, passwordEncoding) {
  const path = currentExtractPath();
  if (!path) { setFieldError($('open-path'), '请输入或选择压缩包文件路径'); $('open-path').focus(); toast('请先填写压缩包路径', 'warning'); return; }
  // 换包只清已绑定其它包的密码；未绑定的保留试用（先设密码后开包）
  if (sessionPassword && sessionPasswordPath && sessionPasswordPath !== path) clearSessionPassword();
  const cached = cachedPasswordFor(path);
  const usePwd = password !== undefined ? password : cached.password;
  const useEnc = password !== undefined
    ? (passwordEncoding || '')
    : cached.passwordEncoding;
  const seq = listGuard.next();
  if (listAbort) listAbort.abort?.();
  const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
  listAbort = ctrl;
  listingBusy = true;
  setOpenError('');
  if (typeof clearFieldError === 'function') clearFieldError($('open-path'));
  syncExtractMode();
  try {
    const result = await api('/api/list', 'POST', {
      path, paged: true, codepage: $('codepage').value,
      password: usePwd, passwordEncoding: useEnc
    }, 60000, ctrl?.signal || null);
    // 丢弃迟到请求，避免覆盖新包列表
    if (!listGuard.isCurrent(seq) || currentExtractPath() !== path) return;
    // 用输入框原值绑定（后端返回的是规范化路径）
    result.path = path;
    listing = result;
    listing.selectAll = true;
    renderListing();
    // 后缀兜底需告知用户，避免误认为已确认
    if (listing.notice) toast(listing.notice);
    // 自动匹配成功则以它为准；否则绑定本次输入的密码
    if (listing.autoPassword && listing.autoPassword.used) {
      clearSessionPassword();
      toast('已自动匹配密码（来源：' + listing.autoPassword.source + '）');
    } else if (usePwd) {
      setSessionPassword(usePwd, useEnc, path);
    } else if (password !== undefined) {
      // 显式传入空密码也要清掉旧绑定，否则同名包下次会沿用旧缓存密码
      clearSessionPassword();
    }
    // 从文件管理器打开且开启自动开始解压：列出内容后直接开始
    consumeAutoStartAfterList(path, result);
  } catch (e) {
    if (!listGuard.isCurrent(seq) || currentExtractPath() !== path) return;
    if (e.name === 'AbortError') return;
    if (e.needPassword) {
      // 先清失效缓存再弹框，避免输错后无法重输；取消弹窗后页面仍保留原因
      clearSessionPassword();
      setOpenError('需要密码：' + (e.message || '请输入解压密码'));
      askPassword(e.message, (pwd, encoding) => {
        if (listGuard.isCurrent(seq) && currentExtractPath() === path) doList(pwd, encoding);
        else clearAutoStartPending();
      }, 'extract', clearAutoStartPending);
      return;
    }
    // 密码错误则清掉本包缓存
    clearAutoStartPending();
    if (e.message && (e.message.indexOf('密码错误') >= 0 || e.message.indexOf('wrong password') >= 0)) {
      clearSessionPassword();
    }
    
    if (e.message && e.message.indexOf('无法识别该文件为压缩包') >= 0) {
      showAlert('无法打开', e.message + '。请选择压缩包文件。');
      listing = null;
      renderListing();
      setOpenError(e.message + '。请选择压缩包文件。');
      return;
    }
    toast('打开失败: ' + e.message, 'error');
    setOpenError('打开失败: ' + e.message);
  } finally {
    if (listGuard.isCurrent(seq)) {
      listingBusy = false;
      if (listAbort === ctrl) listAbort = null;
      syncExtractMode();
    }
  }
}

// 仅用于界面显示：按 1024 进位、四舍五入到 1 位小数（大数进位后可能升一级），
// 与后端 _human_bytes / 7z 日志口径不同，复制与日志原文不经过这里，不要跨语言统一。
function humanSize(n) {
  const v = Number(n);
  if (!v) return '0 B';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0, x = v;
  while (x >= 1024 && i < u.length - 1) { x /= 1024; i++; }
  let s = i === 0 ? String(x) : x.toFixed(x >= 10 ? 0 : 1);
  // 四舍五入可能进位到 1024（如 1048575B），需再升一级
  if (Number(s) >= 1024 && i < u.length - 1) {
    i++; s = (Number(s) / 1024).toFixed(1);
  }
  return s + ' ' + u[i];
}

// 只改显示单位，复制输出仍用接口原始日志

function formatLogSizes(text) {
  return text.replace(/^(\s*(?:Physical Size|Packed Size|Size|Compressed)\s*[:=]\s*)(\d+)\s*$/gm,
    (m, prefix, n) => prefix + humanSize(Number(n)));
}

function jobLogText(j) {
  const raw = (j.log && j.log.length) ? j.log.join('\n') : (j.error || '暂无输出');
  return formatLogSizes(raw);
}

// —— 职责：成员树构建、勾选态与渲染 ——
let treeRoot = null;
let treeNodes = new Map();
let treeCountsStale = false;
// 复用 Collator，万级成员每次新建太贵
const NAME_COLLATOR = new Intl.Collator('zh-Hans-CN', { numeric: true, sensitivity: 'base' });


// 深层默认折叠：全展开会造全量DOM且勾选遍历整树，界面卡住

// 按 FixedPath 建树，中间目录才显示正确名字
function entryShownPath(e) {
  const raw = (e && e.FixedPath && $('codepage').value) ? e.FixedPath : ((e && e.Path) || '');
  return raw.replace(/\\/g, '/');
}
function buildEntryTree(entries) {
  treeNodes = new Map();
  const root = { name: '', path: '', folder: true, entry: null, children: new Map(), _expanded: true, _parent: null };
  const expandTop = entries.length <= 200;
  for (const e of entries) {
    const full = entryShownPath(e);
    const parts = full.split('/').filter(part => part && part !== '.');
    let node = root, acc = '';
    parts.forEach((part, i) => {
      acc = acc ? acc + '/' + part : part;
      const isLast = i === parts.length - 1;
      let child = node.children.get(part);
      if (!child) {
        child = { name: part, path: acc, folder: isLast ? !!e.Folder : true,
                  entry: isLast ? e : null, children: new Map(), _expanded: expandTop && i === 0, _parent: node };
        node.children.set(part, child);
        treeNodes.set(acc, child);
      } else if (isLast && e.Folder) {
        child.folder = true; child.entry = e;
      }
      node = child;
    });
  }
  computeNodeSizes(root);
  initTreeSelection(root);
  return root;
}

// 显式栈后序（非递归）算大小并缓存，承受上千层畸形路径

function computeNodeSizes(root) {
  if (!root) return 0;
  const stack = [[root, false]];
  while (stack.length) {
    const top = stack[stack.length - 1];
    const node = top[0];
    if (!top[1]) {
      top[1] = true;                      
      for (const c of node.children.values()) stack.push([c, false]);
      continue;
    }
    stack.pop();
    let childSum = 0;
    for (const c of node.children.values()) childSum += c._size || 0;
    const own = node.entry ? (Number(node.entry.Size) || 0) : 0;
    node._size = (node.children.size ? 0 : own) + childSum;
  }
  return root._size || 0;
}
// 只收集叶子（文件名），目录自身不进入 selected/提交成员；迭代防深目录爆栈。
function treePaths(node, out) {
  const stack = [node];
  while (stack.length) {
    const n = stack.pop();
    if (n.children.size) for (const c of n.children.values()) stack.push(c);
    else if (!n.folder) out.push(n.path);
  }
  return out;
}
function allTreePaths() {
  const out = [];
  if (treeRoot) for (const c of treeRoot.children.values()) treePaths(c, out);
  return out;
}
// 建树/全选切换后一次性初始化每个节点的可选叶子数与已选数，之后勾选只做局部增量更新
function initTreeSelection(root) {
  if (listing && !(listing.selected instanceof Set)) listing.selected = new Set(listing.selected || []);
  const set = (listing && listing.selected) || new Set();
  const all = !!(listing && listing.selectAll);
  const stack = [];
  if (root) stack.push([root, false]);
  while (stack.length) {
    const top = stack[stack.length - 1];
    const node = top[0];
    if (!top[1]) {
      top[1] = true;
      for (const c of node.children.values()) stack.push([c, false]);
      continue;
    }
    stack.pop();
    if (node.children.size) {
      let total = 0, hits = 0;
      for (const c of node.children.values()) { total += c._leafTotal || 0; hits += c._checkedCount || 0; }
      node._leafTotal = total; node._checkedCount = hits;
    } else {
      const total = node.folder ? 0 : 1;
      node._leafTotal = total;
      node._checkedCount = total && (all || set.has(node.path)) ? 1 : 0;
    }
  }
  treeCountsStale = false;
}
function nodeState(node) {
  if (!node || !node._leafTotal) return 'unchecked';
  if (listing && listing.selectAll) return 'checked';
  if (treeCountsStale || !listing || !listing.selected || !listing.selected.size) return 'unchecked';
  return node._checkedCount === 0 ? 'unchecked' : (node._checkedCount === node._leafTotal ? 'checked' : 'partial');
}

function totalExtractSize() {
  if (!treeRoot) return 0;
  let total = 0;
  for (const c of treeRoot.children.values()) total += c._size || 0;
  return total;
}
function setNodeChecked(node, checked) {
  if (!listing || !node) return;
  if (!(listing.selected instanceof Set)) listing.selected = new Set(listing.selected || []);
  if (listing.selectAll) {
    listing.selected = new Set(allTreePaths());
    listing.selectAll = false;
    initTreeSelection(treeRoot);
  } else if (treeCountsStale) {
    initTreeSelection(treeRoot);
  }
  const set = listing.selected;
  const touched = [];
  const stack = [node];
  while (stack.length) {
    const n = stack.pop();
    touched.push(n);
    for (const c of n.children.values()) stack.push(c);
  }
  const old = node._checkedCount;
  for (const n of touched) {
    if (!n.children.size && !n.folder) checked ? set.add(n.path) : set.delete(n.path);
    n._checkedCount = checked ? n._leafTotal : 0;
  }
  const delta = node._checkedCount - old;
  if (delta) for (let p = node._parent; p; p = p._parent) p._checkedCount += delta;
  for (const n of touched) updateRowState(n);
  for (let p = node._parent; p; p = p._parent) updateRowState(p);
  if (filteredTree) renderTree(); else syncTreeHeader();
}

function applyRowState(row, node) {
  const sel = row && row._sel;
  if (!sel || !node) return;
  const st = nodeState(node);
  const next = st === 'checked', ind = st === 'partial';
  if (sel.checked !== next) sel.checked = next;
  if (sel.indeterminate !== ind) sel.indeterminate = ind;
}
function updateRowState(node) {
  if (node && node._row) applyRowState(node._row, node);
}
// 只同步当前可见行，不重算全树状态。
function refreshTreeChecks() {
  for (const row of $('filelist').querySelectorAll('.tree-row')) {
    applyRowState(row, treeNodes.get(row.dataset.path));
  }
  syncTreeHeader();
}

function syncTreeHeader() {
  const total = (treeRoot && treeRoot._leafTotal) || 0;
  const all = !!(listing && total && (listing.selectAll ||
    (!treeCountsStale && treeRoot._checkedCount === total)));
  const any = !!(listing && total && (listing.selectAll ||
    (!treeCountsStale && treeRoot._checkedCount > 0)));
  const selAll = $('sel-all');
  if (selAll) {
    selAll.checked = all;
    selAll.indeterminate = any && !all;
  }
  if (filteredTree) {
    const hits = flatRows.filter(([n]) => nodeState(n) === 'checked').length;
    selAll.checked = hits > 0 && hits === flatRows.length;
    selAll.indeterminate = hits > 0 && hits < flatRows.length;
  }
  syncExtractMode();
  updateSelCount();
}
function makeTreeRow(node, depth, sel) {
  const row = document.createElement('div');
  row.className = 'file-row tree-row';
  row.dataset.path = node.path;
  row.dataset.depth = depth;
  if (row.style.setProperty) row.style.setProperty('--depth', String(Math.min(12, depth)));
  // 缓存行内引用，避免勾选/展开时再 querySelector 整树
  if (!sel) { sel = document.createElement('input'); sel.type = 'checkbox'; }
  const emptyDir = node.folder && !node._leafTotal;
  sel.disabled = !!emptyDir;
  sel.setAttribute('aria-label', '选择 ' + node.name);
  const st = nodeState(node);
  sel.checked = st === 'checked'; sel.indeterminate = st === 'partial';
  sel.onchange = () => setNodeChecked(node, sel.checked);
  row.appendChild(sel);
  let tog = document.createElement('span'); tog.className = 'tree-toggle';
  if (node.children.size) {
    tog = document.createElement('button');
    tog.type = 'button';
    tog.className = 'tree-toggle';
    tog.textContent = node._expanded ? '收起' : '展开';
    tog.setAttribute('aria-label', (node._expanded ? '折叠 ' : '展开 ') + node.name);
    tog.setAttribute('aria-expanded', String(!!node._expanded));
    tog.onclick = () => toggleTreeNode(node);
  }
  row.appendChild(tog);
  const name = document.createElement('span');
  name.className = 'file-name' + (node.folder ? ' folder' : '') + (node.entry && node.entry.Garbled ? ' bad' : '');
  name.textContent = filteredTree ? node.path : node.name;
  
  name.title = node.path || node.name;
  name.onclick = () => { if (node.children.size) return toggleTreeNode(node); if (sel.disabled) return; sel.checked = !sel.checked; sel.onchange(); };
  row.appendChild(name);
  row.appendChild(pathDetails(name.title));
  const sz = document.createElement('span'); sz.className = 'file-size muted';
  sz.textContent = humanSize(node._size || 0);
  row.appendChild(sz);
  row._sel = sel;
  node._row = row;
  return row;
}

let flatRows = [], filteredTree = false, firstRow = -1;
const ROW_HEIGHT = 44;
function sortKids(node) {
  const order = $('tree-sort').value;
  // 子节点集合与 _size 在构建后不变：同一排序方式的子列表缓存复用，避免每次展开/勾选全量重排
  if (node._sorted && node._sorted.order === order && node._sorted.size === node.children.size) {
    return node._sorted.list;
  }
  const ext = n => n.name.split('.').pop();
  const list = [...node.children.values()].sort((a,b) =>
    Number(!!b.folder) - Number(!!a.folder) ||
    (order === 'size' ? b._size - a._size : order === 'type' ? NAME_COLLATOR.compare(ext(a), ext(b)) : 0) ||
    NAME_COLLATOR.compare(a.name,b.name));
  node._sorted = { order, size: node.children.size, list };
  return list;
}
function toggleTreeNode(node) {
  node._expanded = !node._expanded;
  renderTree();
}
function paintTree() {
  const fl = $('filelist');
  const start = Math.max(0, Math.min(flatRows.length - 48, Math.floor(fl.scrollTop / ROW_HEIGHT) - 12));
  if (firstRow === start) return;
  firstRow = start;
  const stop = Math.min(flatRows.length, start + Math.max(48, Math.ceil(fl.clientHeight / ROW_HEIGHT) + 24));
  const spacer = n => {
    const el = document.createElement('div');
    el.className = 'tree-pad';
    el.style.height = n * ROW_HEIGHT + 'px';
    return el;
  };
  for (const row of fl.querySelectorAll('.tree-row')) {
    const node = treeNodes.get(row.dataset.path);
    if (node) node._row = null;
  }
  const fragment = document.createDocumentFragment();
  if (start) fragment.append(spacer(start));
  for (let i = start; i < stop; i++) fragment.append(makeTreeRow(...flatRows[i]));
  if (stop < flatRows.length) fragment.append(spacer(flatRows.length - stop));
  if (!flatRows.length) {
    const empty = document.createElement('p');
    empty.className = 'empty tree-empty';
    empty.textContent = $('tree-search').value.trim() ? '没有匹配搜索条件的文件' : ($('tree-only').checked ? '当前没有已勾选的文件' : '包内没有可解压的文件');
    fragment.appendChild(empty);
  }
  fl.replaceChildren(fragment);
}
function renderTree(reset = false) {
  if (!treeRoot) return;
  const fl = $('filelist');
  const term = $('tree-search').value.trim().toLowerCase();
  const only = $('tree-only').checked;
  filteredTree = !!(term || only);
  flatRows = []; firstRow = -1;
  const stack = [...sortKids(treeRoot)].reverse().map(n => [n,0]);
  while (stack.length) {
    const [node, depth] = stack.pop();
    if (!filteredTree) flatRows.push([node,depth]);
    else if (!node.folder && node.path.toLowerCase().includes(term) && (!only || nodeState(node) === 'checked')) {
      flatRows.push([node,0]);
    }
    if (node.children.size && (filteredTree || node._expanded)) {
      for (const c of [...sortKids(node)].reverse()) stack.push([c,depth+1]);
    }
  }
  $('select-label').textContent = filteredTree ? '全选结果' : '全选';
  if (reset) fl.scrollTop = 0;
  paintTree();
  syncTreeHeader();
}
let paintFrame = 0;
$('filelist').onscroll = () => {
  if (!treeRoot || paintFrame) return;
  paintFrame = requestAnimationFrame(() => { paintFrame = 0; paintTree(); });
};
$('tree-search').oninput = $('tree-sort').onchange = $('tree-only').onchange = () => {
  clearTimeout(searchDelay);
  const current = listing;
  if (!listing?.paged) {
    // 本地过滤同样短防抖，避免每个字符都全树遍历重建；排序/勾选单次事件几乎无感
    searchDelay = setTimeout(() => { if (current === listing) renderTree(true); }, 120);
    return;
  }
  searchDelay = setTimeout(() => { if (current === listing) loadPage(0); }, 200);
};
for (const id of ['tree-expand','tree-collapse']) $(id).onclick = () => {
  for (const node of treeNodes.values()) node._expanded = id === 'tree-expand';
  $('tree-search').value = '';
  $('tree-only').checked = false;
  renderTree(true);
};

function renderListing() {
  clearTimeout(searchDelay);
  $('pages').hidden = !listing?.paged;
  $('tree-expand').hidden = $('tree-collapse').hidden = !!listing?.paged;
  if (!listing) {
    syncListCardMode();
    flatRows = []; filteredTree = false;
    treeRoot = null;
    treeNodes = new Map();
    treeCountsStale = false;
    $('panel-extract').classList.remove('compact-source');
    $('filelist').innerHTML = '';
    $('list-summary').textContent = '';
    syncExtractMode();
    $('sel-count').textContent = '';
    return;
  }
  if (!(listing.selected instanceof Set)) listing.selected = new Set(listing.selected || []);
  // 仅列表原隐藏时滚动，避免打断当前位置
  const justOpened = $('list-card').hidden;
  syncListCardMode();
  if (justOpened) {
    requestAnimationFrame(() => {
      const card = $('list-card');
      const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      if (card && card.scrollIntoView) card.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'nearest' });
    });
  }
  const fmt = listing.format ? (' · ' + listing.format.toUpperCase()) : (listing.zip ? ' · ZIP' : '');
  // 先定编码再建树，否则会按乱码路径建树
  if (listing.guessedCodepage && !$('codepage').value) {
    $('codepage').value = listing.guessedCodepage;
    toast(`检测到非 UTF-8 文件名，已按 ${listing.guessedCodepage.toUpperCase()} 还原`);
  } else if (listing.suggestCodepage && !$('codepage').value) {
    toast('文件名可能乱码，选「文件名编码」GBK 后重新打开');
  }
  $('tree-search').value = '';
  $('tree-only').checked = false;
  $('fallback-note').hidden = !listing.fromSuffix;
  if (listing.paged) {
    treeRoot = null;
    treeNodes.clear();
    flatRows = [];
    $('tree-sort').value = 'name';
    $('panel-extract').classList.add('compact-source');
    $('list-summary').textContent = listing.count + ' 项' + fmt + ' · 分页浏览文件';
    listing.exclude = true;
    listing.selectedBytes = listing.totalBytes;
    drawPage();
    updateDestination();
    return;
  }
  treeRoot = buildEntryTree(listing.entries);
  $('panel-extract').classList.add('compact-source');
  updateDestination();
  const total = totalExtractSize();
  const sizeText = total ? ' · 解压后共 ' + humanSize(total) : '';
  $('list-summary').textContent = `${listing.count} 项${fmt}${sizeText}`;
  renderTree(true);
}

function updateSelCount() {
  let n = 0;
  if (listing) {
    if (listing.selectAll) n = (treeRoot && treeRoot._leafTotal) || 0;
    else if (listing.selected) n = listing.selected instanceof Set ? listing.selected.size : listing.selected.length;
  }
  let size = 0;
  if (listing?.selectAll) size = totalExtractSize();
  else if (listing) for (const p of listing.selected || []) size += treeNodes.get(p)?._size || 0;
  $('sel-count').textContent = '已选 ' + n + ' / ' + (treeRoot?._leafTotal || 0) + ' 项 · ' + humanSize(size);
}
$('sel-all').onchange = () => {
  if (listing?.paged) {
    listing.selected.clear();
    listing.exclude = $('sel-all').checked;
    listing.selectedBytes = listing.exclude ? listing.totalBytes : 0;
    drawPage();
    if ($('tree-only').checked) loadPage(0);
    return;
  }
  if (!listing || !treeRoot) return;
  const checked = $('sel-all').checked;
  if (filteredTree) {
    if (listing.selectAll) listing.selected = new Set(allTreePaths());
    listing.selectAll = false;
    for (const [n] of flatRows) checked ? listing.selected.add(n.path) : listing.selected.delete(n.path);
    initTreeSelection(treeRoot);
    renderTree();
    return;
  }
  listing.selected = new Set();
  listing.selectAll = checked;
  treeCountsStale = !checked;
  refreshTreeChecks();
};


function pathDetails(path) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'ghost path-details';
  btn.textContent = '…';
  btn.title = '查看完整路径';
  btn.setAttribute('aria-label', '查看完整路径：' + path);
  btn.onclick = () => showAlert(btn.title, path);
  return btn;
}

let searchDelay, pageLoading = false;
function syncPageControls(loading = pageLoading) {
  const {offset = 0, entries = [], matched = 0} = listing || {};
  $('page-prev').disabled = loading || !offset;
  $('page-next').disabled = loading || offset + entries.length >= matched;
  $('page-toggle').disabled = loading || !entries.length;
}
async function loadPage(offset) {
  const current = listing;
  if (!current) return;
  const request = current.pageRequest = {};
  if (current.pageAbort) current.pageAbort.abort();
  const abort = current.pageAbort = new AbortController();
  const only = $('tree-only').checked;
  pageLoading = true;
  let rendered = false;
  $('filelist').setAttribute('aria-busy', 'true');
  $('page-range').textContent = '正在加载…';
  syncPageControls(true);
  try {
    const page = await api('/api/list-page','POST',{
      path: current.path, listingId: current.listingId, offset,
      query: $('tree-search').value, sort: $('tree-sort').value, only,
      exclude: current.exclude, ids: only ? [...current.selected] : []
    }, 30000, abort.signal);
    if (current !== listing || request !== current.pageRequest) return;
    Object.assign(current, {entries:page.entries, offset:page.offset, matched:page.matched});
    drawPage();
    $('filelist').scrollTop = 0;
    rendered = true;
  } catch (err) {
    if (err.name !== 'AbortError' && listing === current && request === current.pageRequest) {
      showAlert('分页加载失败', err.message + '。当前页内容已保留，可重试。');
    }
  } finally {
    if (listing === current && request === current.pageRequest) {
      pageLoading = false;
      $('filelist').setAttribute('aria-busy', 'false');
      if (rendered) syncPageControls(); else drawPage();
    }
  }
}
function drawPage() {
  const {offset, entries, matched, fileCount, selected, exclude} = listing;
  const chosen = e => selected.has(e.memberId) !== exclude;
  const fl = $('filelist');
  const frag = document.createDocumentFragment();
  const toggle = $('page-toggle');
  const update = () => {
    const n = exclude ? fileCount - selected.size : selected.size;
    listing.selectAll = n === fileCount;
    listing.empty = !n;
    $('select-label').textContent = '全选整个包';
    $('sel-all').checked = listing.selectAll;
    $('sel-all').indeterminate = n > 0 && !listing.selectAll;
    $('sel-count').textContent = '已选 ' + n + ' / ' + fileCount + ' 项 · ' + humanSize(listing.selectedBytes);
    toggle.textContent = entries.length && entries.every(chosen) ? '取消本页' : '选择本页';
    syncExtractMode();
  };
  function change(e, checked) {
    if (chosen(e) === checked) return;
    if (checked !== exclude) selected.add(e.memberId);
    else selected.delete(e.memberId);
    listing.selectedBytes += checked ? e.Size : -e.Size;
  }
  for (const e of entries) {
    const row = document.createElement('div');
    row.className = 'tree-row file-row';
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.checked = chosen(e);
    box.setAttribute('aria-label',e.Path);
    box.onchange = () => {
      change(e, box.checked);
      update();
      if ($('tree-only').checked) loadPage(offset);
    };
    const name = document.createElement('span');
    name.className = 'file-name';
    name.textContent = name.title = e.Path;
    name.onclick = () => box.click();
    const size = document.createElement('span');
    size.className = 'file-size muted';
    size.textContent = humanSize(e.Size);
    row.append(box,name,pathDetails(e.Path),size);
    frag.appendChild(row);
  }
  if (!entries.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '没有匹配的文件，可调整搜索词或关闭「只看已选」';
    frag.appendChild(empty);
  }
  fl.replaceChildren(frag);
  toggle.onclick = () => {
    const check = !entries.every(chosen);
    for (const e of entries) change(e, check);
    drawPage();
    if ($('tree-only').checked) loadPage(offset);
  };
  syncPageControls();
  $('page-prev').onclick = () => { if (!pageLoading) loadPage(Math.max(0, offset - 200)); };
  $('page-next').onclick = () => { if (!pageLoading) loadPage(offset + 200); };
  $('page-range').textContent = matched ? (offset + 1) + '–' + (offset + entries.length) + ' / ' + matched : '无匹配文件';
  update();
}

// —— 职责：来源列表与统计 ——
const sourceStats = {};   
function cacheSourceStats(items, list) {
  items.forEach((it, i) => {
    if (list[i] != null) sourceStats[list[i]] = it;
    if (it.path) sourceStats[it.path] = it;
  });
}
// /api/stat 单次≤200路径（core.py:67），超量400
// 分批请求，避免超200时整批400、所有chip无大小
const STAT_BATCH = 200;
const STAT_CONCURRENCY = 4;
async function statPaths(paths) {
  const batches = [];
  for (let i = 0; i < paths.length; i += STAT_BATCH) batches.push(paths.slice(i, i + STAT_BATCH));
  const results = new Array(batches.length);
  let next = 0;
  // 分批并发但保留顺序；服务端线程池有限，固定上限避免海量路径打满
  async function worker() {
    while (next < batches.length) {
      const idx = next++;
      const r = await api('/api/stat', 'POST', { paths: batches[idx] });
      results[idx] = r.items || [];
    }
  }
  const workers = Math.min(STAT_CONCURRENCY, batches.length);
  await Promise.all(Array.from({ length: workers }, worker));
  return results.flat();
}
const srcStatGuard = createStaleGuard();
// 多选写回也走此函数，否则 chip 显示不出大小
function refreshSources() { renderSources(); loadSourceStats(); }
async function loadSourceStats() {
  if (!sources.length) return;
  const seq = srcStatGuard.next();
  try {
    const list = sources.slice();
    const items = await statPaths(list);
    if (!srcStatGuard.isCurrent(seq)) return;
    cacheSourceStats(items, list);
    renderSources();
  } catch (e) {
    if (srcStatGuard.isCurrent(seq)) toast('无法读取文件大小：' + e.message, 'warning');
  }
}


function renderChips(containerId, list, withStats, onRemove) {
  const c = $(containerId);
  if (!c) return;
  c.innerHTML = '';
  const short = list.map(p => p.split('/').pop());
  const duplicate = new Set(), seen = new Set();
  for (const name of short) {
    if (seen.has(name)) duplicate.add(name);
    seen.add(name);
  }
  // 按 basename 分组：只有同 basename 的路径才可能共享后缀，消歧时避免每次全表扫描
  const byBase = new Map();
  for (const p of list) {
    const base = p.split('/').pop();
    if (!byBase.has(base)) byBase.set(base, []);
    byBase.get(base).push(p);
  }
  // 预先把每个组内所有后缀的出现次数算好，消歧时按层数查表而非对每个 chip 线性扫描 rivals
  const suffixCounts = new Map();
  for (const [base, group] of byBase) {
    if (group.length < 2) continue;
    const uniq = new Set(group);
    if (uniq.size < 2) continue;
    const counts = new Map();
    for (const p of uniq) {
      const parts = p.split('/');
      let suffix = parts[parts.length - 1];
      // 只统计「有前缀」的后缀：旧逻辑用 p.endsWith('/'+suffix)，等长的整条路径不算对手
      for (let count = 2; count < parts.length; count++) {
        suffix = parts[parts.length - count] + '/' + suffix;
        counts.set(suffix, (counts.get(suffix) || 0) + 1);
      }
    }
    suffixCounts.set(base, counts);
  }
  list.forEach((s, i) => {
    const chip = document.createElement('span'); chip.className = 'chip';
    chip.dataset.path = s;   
    const name = document.createElement('span'); name.className = 'chip-name';
    name.title = s;
    name.tabIndex = 0;
    name.setAttribute('role','button');
    name.onclick = () => showAlert('完整路径',s);
    name.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); name.click(); } };
    name.textContent = short[i] || s;
    if (duplicate.has(short[i])) {
      const parts = s.split('/');
      const counts = suffixCounts.get(short[i]);
      if (counts) {
        let suffix = short[i];
        for (let count = 2; count <= parts.length; count++) {
          suffix = parts[parts.length - count] + '/' + suffix;
          name.textContent = suffix;
          if (counts.get(suffix) === 1) break;
        }
      } else {
        // 列表里只有完全相同的重复路径时，旧逻辑在 count=2 即判定无对手
        const rivals = byBase.get(short[i]) || [];
        for (let count = 2; count <= parts.length; count++) {
          const suffix = parts.slice(-count).join('/');
          name.textContent = suffix;
          if (!rivals.some(p => p !== s && p.endsWith('/' + suffix))) break;
        }
      }
    }
    chip.appendChild(name);
    if (withStats) {
      const st = sourceStats[s];
      const meta = document.createElement('span'); meta.className = 'chip-meta muted';
      if (!st) meta.textContent = '大小未知';
      if (st && !st.error) {
        meta.textContent = humanSize(st.size) + (st.dir ? ' · ' + st.files + ' 个文件' : '');
      } else if (st && st.error) {
        meta.textContent = '不可读';
      }
      chip.appendChild(meta);
    }
    const x = document.createElement('button');
    x.className = 'chip-x'; x.type = 'button'; x.textContent = '×';
    x.setAttribute('aria-label', '移除 ' + s);
    x.onclick = () => onRemove(i, s);
    chip.appendChild(x); c.appendChild(chip);
  });
}


// 以原始路径为 key 回填，chip 用 extractSelection 路径才能命中；stat 保序


let extractStatKey = '';
let extractStatTimer = null;
function loadExtractStats() {
  clearTimeout(extractStatTimer);
  extractStatTimer = setTimeout(loadExtractStatsNow, 250);
}
const extractStatGuard = createStaleGuard();
async function loadExtractStatsNow() {
  const list = extractSelection();
  const key = list.join(', ');
  if (!key || key === extractStatKey) return;
  extractStatKey = key;
  const seq = extractStatGuard.next();
  try {
    const items = await statPaths(list);   // 分批拉，避免超200整批400
    if (!extractStatGuard.isCurrent(seq) || extractSelection().join(', ') !== key) return;
    cacheSourceStats(items, list);
    // 不调用 renderExtractChips，避免递归触发本函数
    renderChips('extract-chips', extractSelection(), true, removeExtractAt);
    syncExtractMode();
  } catch (e) {
    if (extractStatGuard.isCurrent(seq)) extractStatKey = '';   // 统计仅装饰，失败允许下次重试
  }
}
function renderSources() {
  renderChips('src-chips', sources, true, (i, s) => {
    sources.splice(i, 1); delete sourceStats[s]; renderSources();
  });
  syncArchiveButton();
  packSummary();
  syncArchiveFormatOptions({ quiet: true });   
}


function syncArchiveButton() {
  const typed = !!($('src-path').value || '').trim();
  const btn = $('btn-archive');
  if (typeof archiving !== 'undefined' && archiving) {
    btn.textContent = '正在提交压缩…';
    btn.disabled = true;
    $('btn-add-src').disabled = true;
    return;
  }
  btn.disabled = !(sources.length > 0 || typed);
  if (sources.length) {
    const stats = sources.map(p => sourceStats[p]);
    const known = stats.every(st => st && !st.error);
    const files = known ? stats.reduce((a, st) => a + (st.dir ? (st.files || 0) : 1), 0) : null;
    const size = known ? stats.reduce((a, st) => a + (st.size || 0), 0) : 0;
    btn.textContent = '开始压缩(' + (files != null ? files + ' 个文件' + ' · ' + humanSize(size) : sources.length + ' 项') + ')';
  } else {
    btn.textContent = '开始压缩';
  }
  $('btn-add-src').disabled = !typed || (typeof addingSources !== 'undefined' && addingSources);
  $('btn-add-src').textContent = (typeof addingSources !== 'undefined' && addingSources) ? '添加中…' : '添加';
}

function currentDir() {
  
  const first = sources[0] || '';
  if (first && first.includes('/')) {
    const dir = parentPath(first);
    if (dir) return dir;   // 卷根无上级，回退主目录
  }
  return (cfg && cfg.home) || '/vol1/1000';
}

function defaultOut() {
  const typed = normalizePathList($('src-path').value);
  const first = sources[0] || typed[0] || '';
  const base = first.split('/').pop().replace(/\.[^.]+$/, '') || 'archive';
  return currentDir() + '/' + base + '.' + $('archive-fmt').value;
}


// Set 只增会无限累积任务id，按插入序淘汰最旧的（已不在列表，安全）

const SEEN_JOBS_MAX = 500;

// —— 职责：任务页的下载器连接和按目录配置的监控任务 ——
let downloadBusy = false;
let editingDownload = '';
let downloadRevision = 'initial';
const downloadNames = {fnos:'飞牛下载中心', baidu:'百度网盘'};
let downloadEditVersion = 0;
let downloadProviderErrors = {};
let downloadCollapsed = false;
let downloadToggledByUser = false;
let downloadHistoryPreview = null;
let downloadHistoryRule = '';
let downloadHistoryBusy = false;
let downloadRules = [];
let downloadStatus = null;
let downloadPollTimer = null;
let downloadPollInFlight = false;
let downloadPollFailures = 0;

function applyDownloadCollapsed() {
  $('download-body').hidden = downloadCollapsed;
  $('download-toggle').textContent = downloadCollapsed ? '展开' : '收起';
  $('download-toggle').setAttribute('aria-expanded', String(!downloadCollapsed));
}

function sameDownloadProviders(a, b) {
  return [...a].sort().join(',') === [...b].sort().join(',');
}

function duplicateDownloadRule(config) {
  return downloadRules.some(rule => rule.id !== editingDownload &&
    (rule.source || '') === config.source && (rule.dest || '') === config.dest &&
    sameDownloadProviders(rule.providers || [], config.providers));
}

function clearDownloadPoll() {
  if (downloadPollTimer != null) { clearTimeout(downloadPollTimer); downloadPollTimer = null; }
}

function downloadPollActive(view) {
  return !!view && (view.connected || view.sessionSaved) &&
    (view.rules || []).some(rule => rule.enabled);
}

function scheduleDownloadPoll(view = downloadStatus, overrideDelay) {
  clearDownloadPoll();
  const state = view;
  if (!state || (typeof document !== 'undefined' && document.hidden)) return;
  if (typeof activeTab !== 'undefined' && activeTab !== 'tasks') return;
  if (!downloadPollActive(state)) return;
  const interval = Math.max(1, Math.min(3600, Number(state.checkInterval) || 3)) * 1000;
  let delay;
  if (typeof overrideDelay === 'number') delay = overrideDelay;
  else if (typeof state.serverNow !== 'number') return;
  else if (typeof state.nextCheck === 'number') {
    const remaining = (state.nextCheck - state.serverNow) * 1000;
    delay = remaining > 80 ? remaining + 180 : 250;
  } else {
    // 刚启用或刚修改间隔时后台会在下一轮登记 nextCheck。
    delay = 300;
  }
  // 失败退避由 overrideDelay 显式指定，不受常规检查间隔上限二次截断。
  delay = typeof overrideDelay === 'number' ? Math.max(120, delay)
    : Math.max(120, Math.min(delay, interval + 1000));
  downloadPollTimer = setTimeout(() => { downloadPollTimer = null; pollDownloadStatus(); }, delay);
}

async function pollDownloadStatus() {
  if (downloadPollInFlight) return;
  if ((typeof document !== 'undefined' && document.hidden) ||
      (typeof activeTab !== 'undefined' && activeTab !== 'tasks')) return;
  if (!downloadStatus || !downloadPollActive(downloadStatus)) return;
  if (downloadBusy) { scheduleDownloadPoll(downloadStatus, 250); return; }
  downloadPollInFlight = true;
  const revision = downloadRevision;
  try {
    const result = await api('/api/downloads', 'POST', {action:'list', revision});
    downloadPollFailures = 0;
    if ((typeof document !== 'undefined' && document.hidden) ||
        (typeof activeTab !== 'undefined' && activeTab !== 'tasks')) return;
    if (downloadBusy || revision !== downloadRevision) {
      if (downloadStatus) scheduleDownloadPoll(downloadStatus);
      return;
    }
    if (result.unchanged) {
      if (downloadStatus) {
        downloadStatus = {...downloadStatus, nextCheck: result.nextCheck, serverNow: result.serverNow};
        if (result.checked && typeof result.checked === 'object' && Array.isArray(downloadStatus.rules)) {
          for (const rule of downloadStatus.rules) {
            if (rule && Object.prototype.hasOwnProperty.call(result.checked, rule.id)) rule.checked = result.checked[rule.id];
          }
        }
        syncDownloadRuleDetails(downloadStatus.rules || []);
      }
      scheduleDownloadPoll(downloadStatus);
      return;
    }
    if (result.revision !== downloadRevision) { renderDownloads(result); return; }
    downloadStatus = result;
    syncDownloadRuleDetails(result.rules || []);
    scheduleDownloadPoll(result);
  } catch (e) {
    downloadPollFailures += 1;
    if (downloadStatus) {
      const backoff = Math.max(1000, Math.min(10000, 1000 * Math.pow(2, downloadPollFailures - 1)));
      scheduleDownloadPoll({...downloadStatus, nextCheck: null}, backoff);
    }
  } finally {
    downloadPollInFlight = false;
  }
}

function closeHistoryModal() {
  downloadHistoryPreview = null;
  downloadHistoryRule = '';
  closeModal('download-history-modal');
}

function openHistoryModal(ruleId, preview) {
  downloadHistoryPreview = preview || {token:'', lines:[], candidates:[]};
  downloadHistoryRule = ruleId;
  $('download-history-report').textContent = (downloadHistoryPreview.lines || []).join('\n');
  const list = $('download-history-list');
  list.replaceChildren();
  const items = downloadHistoryPreview.candidates || [];
  list.hidden = !items.length;
  $('download-history-tools').hidden = !items.length;
  $('download-history-error').textContent = '';
  for (const item of items) {
    const row = document.createElement('label');
    row.className = 'history-item';
    const box = document.createElement('input');
    box.type = 'checkbox'; box.checked = true; box.value = item.id;
    const path = document.createElement('span');
    path.className = 'history-path'; path.textContent = item.path;
    const meta = document.createElement('span');
    meta.className = 'history-meta'; meta.textContent = item.provider + ' · ' + humanSize(item.size);
    row.append(box, path, meta);
    list.append(row);
  }
  const ok = $('download-history-ok');
  ok.hidden = !items.length;
  ok.disabled = false;
  $('download-history-cancel').textContent = items.length ? '取消' : '关闭';
  openModal('download-history-modal', items.length ? '#download-history-ok' : '#download-history-cancel');
}

function setHistorySelection(checked) {
  for (const box of $('download-history-list').querySelectorAll('input[type=checkbox]')) box.checked = checked;
  $('download-history-error').textContent = '';
}

function selectedDownloadProviders() {
  return Object.keys(downloadNames).filter(key => $('download-provider-' + key).checked);
}

function applyProviderAvailability() {
  for (const key of Object.keys(downloadNames)) {
    const box = $('download-provider-' + key);
    const unavailable = !!downloadProviderErrors[key];
    if (!editingDownload) {
      if (unavailable) box.checked = false;
      box.disabled = unavailable;
    } else {
      box.disabled = unavailable && !box.checked;
    }
  }
}

function syncDownloadOptions() {
  const follow = $('download-follow').checked;
  const fullDisk = !$('download-source').value.trim();
  $('download-recursive').disabled = fullDisk;
  if (fullDisk) $('download-recursive').checked = true;
  $('download-full-hint').hidden = !fullDisk;
  $('download-seed-row').hidden = !$('download-provider-fnos').checked;
  $('download-custom').hidden = follow;
  $('download-follow-hint').hidden = !follow;
  $('download-order-row').hidden = !$('download-password').checked;
  $('download-nested-options').hidden = !$('download-nested').checked;
  $('download-carriers-row').hidden = !$('download-hidden').checked || !$('download-clean').checked;
  const warnings = [];
  if ((follow ? currentSettings().defaultPolicy : $('download-policy').value) === 'overwrite')
    warnings.push('将覆盖输出目录中的同名文件。');
  if ($('download-delete').checked)
    warnings.push(fullDisk
      ? '删除原包需原包和所在目录的写权限；无权限的下载不会入队。'
      : '删除可能影响做种或后续校验。');
  $('download-risk').hidden = !warnings.length;
  $('download-risk').textContent = warnings.join(' ');
}

function downloadConfig() {
  const followGlobal = $('download-follow').checked;
  const options = {};
  for (const field of $('download-custom').querySelectorAll('[data-dl]')) {
    if (field.type === 'number' && !field.validity.valid) {
      if (followGlobal || !$('download-nested').checked) continue;
      setFieldError(field, '请输入有效的数值（' + (field.min !== '' ? '不小于 ' + field.min : '符合范围') + (field.max !== '' ? '，且不大于 ' + field.max : '') + '）');
      field.focus();
      throw Error('请检查嵌套解压的层数、数量和总大小上限');
    }
    options[field.dataset.dl] = field.type === 'checkbox' ? field.checked :
      field.type === 'number' ? field.valueAsNumber : field.value;
  }
  const sourceInput = $('download-source'), destInput = $('download-dest');
  const source = sourceInput.value.trim(), destRaw = destInput.value.trim();
  let sourcePath = '', dest = '', firstInvalid = null;
  try { sourcePath = source ? grantPath(source) : ''; }
  catch (e) { setFieldError(sourceInput, e.message); firstInvalid ||= sourceInput; }
  try { dest = destRaw ? grantPath(destRaw) : ''; }
  catch (e) { setFieldError(destInput, e.message); firstInvalid ||= destInput; }
  if (firstInvalid) { firstInvalid.focus(); throw Error('请修正监控目录或输出目录的路径格式'); }
  return {source: sourcePath,
    dest,
    providers: selectedDownloadProviders(), recursive: source ? $('download-recursive').checked : true,
    seedPolicy: $('download-seed-policy').value,
    followGlobal, deleteOriginal: $('download-delete').checked, options};
}

async function checkDownloadDirs(data, field) {
  const {source, dest, deleteOriginal} = data;
  const dirs = field ? [data[field]] : [source, dest].filter(Boolean);
  if (dirs.length && !await ensureAccess({dirs, exactDirs:true})) throw Error('未取得目录授权，请检查飞牛授权后重试');
  const result = await api('/api/downloads','POST',{action:'validate',field,source,dest,deleteOriginal});
  if (result.verified !== true) throw Error('未确认目录权限，请更新雨压缩后重试');
}

async function pickDownloadDirectory(target, value) {
  const field = target.id === 'download-source' ? 'source' : 'dest';
  const info = $(target.id + '-status');
  const version = downloadEditVersion;
  const previous = target.value;
  info.classList.remove('download-error');
  info.textContent = '正在检查目录权限…';
  try {
    const path = grantPath(value);
    await checkDownloadDirs({[field]:path},field);
    if (version !== downloadEditVersion || target.value !== previous || $('download-form').hidden) return false;
    target.value = path;
    syncDownloadOptions();
    info.textContent = field === 'source' ? '已确认读取权限' : '已确认写入权限';
    return true;
  } catch (e) {
    if (version === downloadEditVersion && target.value === previous) {
      info.classList.add('download-error');
      info.textContent = e.message;
    }
    return false;
  }
}

function editDownload(rule) {
  downloadEditVersion++;
  editingDownload = rule?.id || '';
  const providers = new Set(rule?.providers || []);
  for (const key of Object.keys(downloadNames)) {
    $('download-provider-' + key).checked = rule ? providers.has(key) : !downloadProviderErrors[key];
  }
  $('download-source').value = rule?.source || '';
  $('download-dest').value = rule?.dest || '';
  $('download-recursive').checked = rule?.recursive ?? true;
  $('download-follow').checked = rule ? rule.followGlobal ?? true : false;
  $('download-delete').checked = rule?.deleteOriginal === true;
  $('download-seed-policy').value = rule?.seedPolicy || 'keep';
  const defaults = {...currentSettings(), ...rule?.options};
  defaults.defaultThreads ??= '0';
  defaults.defaultPolicy ??= 'rename';
  if (!rule && defaults.defaultPolicy === 'overwrite') defaults.defaultPolicy = 'rename';
  for (const field of $('download-custom').querySelectorAll('[data-dl]')) {
    const value = defaults[field.dataset.dl];
    if (field.type === 'checkbox') field.checked = !!value;
    else field.value = value;
  }
  $('download-form-title').textContent = rule ? '编辑监控' : '添加监控';
  $('download-save').textContent = rule ? '保存修改' : '保存并启用';
  for (const id of ['download-source-status','download-dest-status','download-form-error']) $(id).textContent = '';
  clearFieldError($('download-source'));
  clearFieldError($('download-dest'));
  $('download-form').hidden = false;
  applyProviderAvailability();
  syncDownloadOptions();
  const first = Object.keys(downloadNames).map(key => $('download-provider-' + key)).find(box => !box.disabled);
  (first || $('download-source')).focus();
}

function hideDownloadLogin() {
  $('download-login').hidden = true;
  $('download-code').value = '';
  $('download-url').removeAttribute('href');
}

const downloadRuleRows = new Map();

function downloadDetailLines(rule) {
  const lines = [];
  if (rule.checked) lines.push(['最近检查 ' + new Date(rule.checked * 1000).toLocaleString(), false]);
  for (const line of String(rule.error || '').split('\n')) if (line) lines.push([line, true]);
  for (const line of String(rule.summary || '').split('\n')) if (line) lines.push([line, false]);
  for (const line of String(rule.last || '').split('\n')) if (line) lines.push([line, false]);
  return lines;
}

function updateDownloadRowDetails(entry, rule) {
  const lines = downloadDetailLines(rule);
  const signature = JSON.stringify(lines);
  if (entry.detailsSig === signature) return;
  entry.detailsSig = signature;
  entry.details.replaceChildren();
  for (const [text, error] of lines) {
    const line = document.createElement('div');
    line.className = error ? 'download-detail download-error' : 'download-detail';
    line.textContent = text;
    entry.details.append(line);
  }
}

function syncDownloadRuleDetails(rules) {
  for (const rule of rules) {
    const entry = downloadRuleRows.get(rule.id);
    if (entry) updateDownloadRowDetails(entry, rule);
  }
}

function createDownloadRuleRow() {
  const row = document.createElement('article');
  const title = document.createElement('strong');
  const paths = document.createElement('p');
  paths.className = 'download-path';
  const prefs = document.createElement('p');
  prefs.className = 'hint';
  const details = document.createElement('div');
  details.className = 'hint download-details';
  const actions = document.createElement('div');
  actions.className = 'path-row';
  row.append(title, paths, prefs, details, actions);
  return {row, title, paths, prefs, details, actions, detailsSig: '', actionsSig: ''};
}

function renderDownloads({connected, sessionSaved = connected, rules = [], providerErrors = {}, revision, loginError, checkInterval = 3, nextCheck = null, serverNow}) {
  downloadRevision = revision || 'initial';
  downloadProviderErrors = {...providerErrors};
  downloadRules = rules;
  downloadStatus = {connected, sessionSaved, rules, checkInterval, nextCheck, serverNow};
  clearDownloadPoll();
  $('download-test-baidu').hidden = !sessionSaved;
  $('download-test-fnos').hidden = !sessionSaved;
  $('download-interval-row').hidden = !sessionSaved;
  if (sessionSaved && document.activeElement !== $('download-interval')) $('download-interval').value = checkInterval;
  const available = [];
  for (const key of Object.keys(downloadNames)) {
    if (!downloadProviderErrors[key]) available.push(downloadNames[key]);
  }
  applyProviderAvailability();
  $('download-limited').hidden = !Object.keys(providerErrors).length;
  $('download-available').textContent = available.length
    ? '当前可用 · ' + available.join('、') + '（查看其他下载器状态）'
    : '暂无可用下载器（查看状态）';
  $('download-unavailable').textContent = Object.entries(providerErrors)
    .map(([key, error]) => downloadNames[key] + ' · ' + error).join('\n');
  $('download-new').hidden = !connected;
  $('download-logout').hidden = !sessionSaved;
  $('download-auth').textContent = sessionSaved || loginError ? '重新授权' : '连接飞牛账号';
  if (loginError) $('download-notice').textContent = loginError;
  const failures = rules.filter(r => r.enabled && r.error);
  const pending = sessionSaved && !connected;
  $('download-summary').textContent = connected
    ? rules.filter(r => r.enabled && !r.error).length + ' 项已启用' + (failures.length ? ' · ' + failures.length + ' 项异常' : '')
    : pending ? '等待检测' : loginError ? '请重新授权' : '未连接';
  if (!connected) $('download-form').hidden = true;
  const list = $('download-list');
  let priority = $('download-priority-hint');
  if (rules.length > 1) {
    if (!priority) {
      priority = document.createElement('p');
      priority.className = 'hint download-priority-hint';
      priority.id = 'download-priority-hint';
      priority.textContent = '多个监控命中同一文件时按列表顺序处理（仅提交一次）；可用「上移」「下移」调整。';
      list.append(priority);
    }
  } else if (priority) {
    priority.remove();
  }
  const seedLabels = {keep:'BT 做种：解压并保留原包', skip:'BT 做种：等待做种完成后再处理', normal:'BT 做种：解压并按监控的删除原包设置'};
  const seen = new Set();
  const rows = [];
  for (const [ruleIndex, rule] of rules.entries()) {
    const key = rule.id || ('index-' + ruleIndex);
    seen.add(key);
    let entry = downloadRuleRows.get(key);
    if (!entry) {
      entry = createDownloadRuleRow();
      downloadRuleRows.set(key, entry);
    }
    const names = (rule.providers || []).map(p => downloadNames[p]).filter(Boolean).join(' + ');
    const scope = rule.source ? (rule.recursive ? '含子目录' : '仅本层') : '全盘下载';
    const titleText = [names, scope,
      rule.enabled ? (rule.error ? '检查失败' : connected ? '已启用' : '等待授权') : '已暂停'].join(' · ');
    if (entry.title.textContent !== titleText) entry.title.textContent = titleText;
    const pathsText = (rule.source
      ? rule.source + '\n→ '
      : '全部下载（仅处理有读写权限的目录）\n→ ') + (rule.dest || '各压缩包所在目录');
    if (entry.paths.textContent !== pathsText) entry.paths.textContent = pathsText;
    const prefsText = [rule.followGlobal === false ? '独立设置' : '跟随全局设置',
      rule.deleteOriginal ? '成功后删除原包' : '保留原包',
      (rule.providers || []).includes('fnos') ? seedLabels[rule.seedPolicy || 'keep'] : ''
    ].filter(Boolean).join(' · ');
    if (entry.prefs.textContent !== prefsText) entry.prefs.textContent = prefsText;
    updateDownloadRowDetails(entry, rule);
    const stable = {...rule};
    delete stable.checked; delete stable.error; delete stable.summary; delete stable.last;
    const actionSig = JSON.stringify([connected, rules.length, ruleIndex, stable]);
    if (entry.actionsSig !== actionSig) {
      entry.actionsSig = actionSig;
      entry.actions.replaceChildren();
      function add(label, click, disabled = false, title = '') {
        const b = document.createElement('button');
        b.className = 'ghost';
        b.type = 'button';
        b.textContent = label;
        b.disabled = disabled;
        if (title) b.title = title;
        b.onclick = click;
        entry.actions.append(b);
      }
      const run = action => refreshDownloads({action, id:rule.id},rule);
      const scopeText = rule.source
        ? '「' + rule.source + '」' + (rule.recursive ? '及子目录' : '')
        : '全部下载目录';
      if (connected && rule.enabled) add('立即检查', () => run('check'));
      if (connected && rule.enabled) add('补查历史', () => run('history'));
      if (connected) add('编辑', () => editDownload(rule));
      if (connected && rules.length > 1) {
        add('上移', () => refreshDownloads({action:'move', id:rule.id, direction:'up'}), ruleIndex === 0,
          '提高优先级');
        add('下移', () => refreshDownloads({action:'move', id:rule.id, direction:'down'}), ruleIndex === rules.length - 1,
          '降低优先级');
      }
      if (connected || rule.enabled) add(rule.enabled ? '暂停' : '启用', () => run(rule.enabled ? 'pause' : 'resume'));
      add('移除', () => showConfirm('移除对' + scopeText + '的监控？已提交的任务和文件不受影响。',
        () => run('remove'), { title: '移除监控', action: '移除', danger: true }));
    }
    rows.push(entry.row);
  }
  for (const [key, entry] of [...downloadRuleRows]) {
    if (!seen.has(key)) {
      entry.row.remove();
      downloadRuleRows.delete(key);
    }
  }
  const desired = priority ? [priority, ...rows] : rows;
  desired.forEach((node, index) => {
    if (list.children[index] !== node) list.insertBefore(node, list.children[index] || null);
  });
  while (list.children.length > desired.length) list.lastElementChild.remove();
  if (!downloadToggledByUser) downloadCollapsed = !connected && !rules.length;
  applyDownloadCollapsed();
  scheduleDownloadPoll(downloadStatus);
}

async function refreshDownloads(request = {action:'list'}, rule) {
  if (downloadBusy) {
    if (request.action !== 'interval') toast('正在处理上一个下载操作，请稍候', 'info');
    else {
      $('download-interval').value = Number(downloadStatus?.checkInterval) || 3;
      toast('正在保存中，请稍候再试', 'info');
    }
    return;
  }
  downloadBusy = true;
  const panel = $('download-panel');
  panel.setAttribute('aria-busy','true');
  const notice = $('download-notice');
  const action = request.action;
  const busyText = {save:'正在确认目录权限并保存…', authorize:'正在获取授权链接…', connect:'正在验证授权码…',
    probe:'正在检测下载器连接…', history:'正在读取历史下载…', disconnect:'正在断开连接…'};
  const quietAction = ['resume','check','pause','remove','move'].includes(action);
  const controlIds = action === 'interval' ? ['download-interval'] :
    action === 'probe' ? ['download-auth', 'download-test-' + request.provider] :
      action === 'save' ? ['download-save'] :
        action === 'authorize' ? ['download-auth'] :
          action === 'connect' ? ['download-connect'] : [];
  const controls = controlIds.map(id => $(id)).filter(Boolean);
  for (const control of controls) control.disabled = true;
  if (action !== 'probe' && action !== 'interval') {
    notice.classList.remove('download-error');
    if (!quietAction) notice.textContent = busyText[action] || '正在处理…';
  }
  // 规则按钮由 refreshDownloads 入口的 downloadBusy 互斥拦截，避免误改「上移/下移」的边界禁用态。
  try {
    if (action === 'save') {
      const config = downloadConfig();
      if (!config.providers.length) throw Error('请至少选择一个下载器');
      if (config.providers.some(key => downloadProviderErrors[key])) throw Error('请先授权或检测所选下载器');
      if (duplicateDownloadRule(config))
        throw Error('已存在相同的监控任务（监控目录、输出目录和下载器选择完全相同），无法重复添加');
      $('download-form-error').textContent = '';
      const version = downloadEditVersion;
      notice.textContent = '正在确认监控和输出目录权限…';
      await checkDownloadDirs(config);
      if (version !== downloadEditVersion || request.id !== editingDownload || $('download-form').hidden ||
          JSON.stringify(config) !== JSON.stringify(downloadConfig())) throw Error('配置已变化，请重新保存');
      Object.assign(request, config);
    } else if (rule && ['resume','check'].includes(action)) {
      await checkDownloadDirs({...rule,deleteOriginal:rule.deleteOriginal});
    }
    const result = await api('/api/downloads', 'POST', request, 60000);
    if (action !== 'probe' && action !== 'interval') {
      notice.textContent = '';
      notice.classList.remove('download-error');
    }
    if (action === 'history') {
      openHistoryModal(request.id, result.history);
      return;
    }
    if (action === 'authorize') {
      const url = new URL(result.url, location.origin);
      if (url.origin !== location.origin || url.pathname !== '/signin') throw Error('授权地址无效');
      const scopes = url.searchParams.getAll('scope');
      if (scopes.length !== 1 || scopes[0] !== 'trim.download.all trim.baidu_netdisk.all') {
        hideDownloadLogin();
        throw Error('授权范围异常，请刷新页面后重试');
      }
      $('download-url').href = url.href;
      $('download-login').hidden = false;
      notice.textContent = '授权页已生成，请在新窗口完成授权后粘贴一次性授权码。';
      return;
    }
    if (action === 'connect' || action === 'disconnect') {
      hideDownloadLogin();
      $('download-report').textContent = '';
      if (action === 'connect') { notice.textContent = '飞牛账号授权已完成。'; notice.classList.remove('download-error'); }
    }
    if (action === 'save' || (action === 'remove' && request.id === editingDownload)) {
      $('download-form').hidden = true;
      editingDownload = '';
    }
    renderDownloads(result);
    if (action === 'probe') {
      notice.classList.remove('download-error');
      notice.textContent = downloadNames[request.provider] + '连接正常；检测不会触发解压。';
      $('download-report').textContent = result.probeReport || '';
    }
    if (action === 'interval') {
      notice.classList.remove('download-error');
      notice.textContent = '检查间隔已保存';
    }
    if (action === 'check') startMonitor(true);
    if (action === 'save') notice.textContent = '目录权限已确认，监控配置已保存';
  } catch (e) {
    if (action === 'save') {
      notice.textContent = '';
      notice.classList.remove('download-error');
      $('download-form-error').textContent = e.message;
      if (e.message === '配置已变化，请重新保存') toast(e.message, 'warning');
    } else if (quietAction) {
      toast(e.message, 'warning');
    } else {
      notice.textContent = e.message;
      notice.classList.add('download-error');
    }
    if (action === 'interval') {
      $('download-interval-status').textContent = e.message;
      $('download-interval').value = Number(downloadStatus?.checkInterval) || 3;
    }
    if (action === 'connect') {
      try {
        const state = await api('/api/downloads', 'POST', {action:'list'});
        renderDownloads(state);
        if (state.loginError === e.message) notice.textContent = '';
      } catch (_) { $('download-summary').textContent = '请刷新连接状态'; }
    }
  } finally {
    downloadBusy = false;
    panel.removeAttribute('aria-busy');
    for (const control of controls) control.disabled = false;
  }
}

for (const name of ['source','dest']) {
  $('download-' + name).oninput = () => {
    clearFieldError($('download-' + name));
    $('download-' + name + '-status').textContent = '';
    syncDownloadOptions();
  };
}
$('download-form').onchange = syncDownloadOptions;
$('download-toggle').onclick = () => { downloadToggledByUser = true; downloadCollapsed = !downloadCollapsed; applyDownloadCollapsed(); };
$('download-new').onclick = () => editDownload();
$('download-cancel').onclick = () => { $('download-form').hidden = true; editingDownload = ''; applyProviderAvailability(); };
for (const provider of Object.keys(downloadNames)) {
  $('download-test-' + provider).onclick = () => refreshDownloads({action:'probe',provider});
}
$('download-history-cancel').onclick = () => { if (!downloadHistoryBusy) closeHistoryModal(); };
$('download-history-select-all').onclick = () => setHistorySelection(true);
$('download-history-select-none').onclick = () => setHistorySelection(false);
$('download-history-ok').onclick = async () => {
  if (downloadHistoryBusy || !downloadHistoryPreview || !downloadHistoryRule) return;
  const ids = [...$('download-history-list').querySelectorAll('input[type=checkbox]:checked')].map(el => el.value);
  if (!ids.length) { $('download-history-error').textContent = '请选择要添加的压缩包'; return; }
  const ruleId = downloadHistoryRule;
  const token = downloadHistoryPreview.token;
  downloadHistoryBusy = true;
  $('download-history-ok').disabled = true;
  $('download-history-error').textContent = '';
  try {
    const result = await api('/api/downloads', 'POST',
      {action:'history_add', id:ruleId, token, ids}, 60000);
    closeModal('download-history-modal');
    downloadHistoryPreview = null;
    downloadHistoryRule = '';
    if (result.rules) renderDownloads(result);
    const parts = [];
    if (result.added) parts.push('已添加 ' + result.added + ' 个解压任务');
    if (result.already) parts.push(result.already + ' 个已提交过');
    if (result.errors) parts.push(result.errors);
    $('download-notice').textContent = parts.join('；') || '未添加任务';
    startMonitor(true);
  } catch (e) {
    $('download-history-error').textContent = e.message;
  } finally {
    downloadHistoryBusy = false;
    $('download-history-ok').disabled = false;
  }
};
applyDownloadCollapsed();
if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && downloadStatus) scheduleDownloadPoll(downloadStatus, 120);
  });
}
const DOWNLOAD_INTERVAL_MIN = 1, DOWNLOAD_INTERVAL_MAX = 3600;
$('download-interval').onchange = () => {
  const input = $('download-interval');
  const status = $('download-interval-status');
  status.textContent = '';
  if (downloadBusy) {
    input.value = Number(downloadStatus?.checkInterval) || 3;
    toast('正在保存中，请稍候再试', 'info');
    return;
  }
  const raw = input.value.trim();
  const n = Number(raw);
  if (!/^\d+$/.test(raw) || n < DOWNLOAD_INTERVAL_MIN || n > DOWNLOAD_INTERVAL_MAX) {
    input.value = Number(downloadStatus?.checkInterval) || 3;
    status.textContent = '检查间隔需在 ' + DOWNLOAD_INTERVAL_MIN + '–' + DOWNLOAD_INTERVAL_MAX + ' 秒之间';
    toast(status.textContent, 'warning');
    return;
  }
  refreshDownloads({action:'interval', seconds: raw});
};
$('download-save').onclick = () => refreshDownloads({action:'save', id:editingDownload});
$('download-auth').onclick = () => refreshDownloads({action:'authorize'});
$('download-cancel-auth').onclick = hideDownloadLogin;
$('download-connect').onclick = () => {
  const code = $('download-code').value.trim();
  if (!code) { setFieldError($('download-code'), '请先粘贴授权页给出的一次性授权码'); $('download-code').focus(); return toast('请先粘贴一次性授权码', 'error'); }
  clearFieldError($('download-code'));
  refreshDownloads({action:'connect',code});
};
$('download-code').onkeydown = (e) => {
  if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    if (!$('download-connect').disabled) $('download-connect').click();
  }
};
$('download-logout').onclick = () => showConfirm('断开后停止查询下载器，保留监控配置；可在飞牛授权管理中撤销设备授权。',
  () => refreshDownloads({action:'disconnect'}), { title: '断开下载联动', action: '断开', danger: true });

// —— 职责：任务轮询、任务行渲染、启动任务 ——
function rememberJob(id) {
  seenJobs.add(id);
  if (seenJobs.size > SEEN_JOBS_MAX) seenJobs.delete(seenJobs.values().next().value);
}
const seenJobs = new Set();
// 内层包密码提示去重：同一 promptId 只弹一次；用户取消=跳过该内层包
const promptedJobPrompts = new Set();
function handleActiveJobPrompt(j) {
  const prompt = j.passwordPrompt;
  if (!prompt || !prompt.id || promptedJobPrompts.has(prompt.id)) return;
  promptedJobPrompts.add(prompt.id);
  if (promptedJobPrompts.size > 200) promptedJobPrompts.delete(promptedJobPrompts.values().next().value);
  askPassword(prompt.message || ('内层压缩包「' + (prompt.name || '') + '」需要密码'), (pwd, encoding) => {
    api('/api/job-password', 'POST', {
      id: j.id, promptId: prompt.id, password: pwd, passwordEncoding: encoding || ''
    }).catch(e => {
      promptedJobPrompts.delete(prompt.id);
      toast('提交压缩包密码失败: ' + e.message);
    });
  }, 'extract', () => {
    api('/api/job-password', 'POST', { id: j.id, promptId: prompt.id, action: 'skip' })
      .catch(e => {
        promptedJobPrompts.delete(prompt.id);
        toast('跳过压缩包失败: ' + e.message);
      });
  });
}
let jobsInFlight = false;     // 上一个任务请求未回来时复用其结果
let jobsInFlightPromise = null;
let monitorScheduleGen = 0;   // 防止等待在途请求期间新排的定时器被旧轮询覆盖
let monitorTimer = null;      // 面板打开时轮询任务列表（setTimeout 链，空闲退避）
let monitorRunning = false;
let monitorKick = false;

const POLL_ACTIVE_MS = 1200;
let monitorDelay = POLL_ACTIVE_MS;

let firstTaskSync = true;

function describe(j) {
  // 进行中任务无 result，不能落到“完成”兜底，否则被误读为已结束
  
  if (!j.done) return j.stage || '';
  const r = j.result || {};
  if (j.cancelled) return '已停止';
  if (j.confirmResolved === 'continued') return '已确认继续解压，任务已重新提交';
  if (j.confirmResolved === 'cancelled') return '已取消解压';
  if (j.needConfirm && !j.ok && j.errorCode !== 'unsafe_archive') return j.error || '体积超限，等待确认';
  if (j.done && !j.ok) return '失败: ' + (j.error || (j.errorCode === 'unsafe_archive' ? '压缩包含不安全的路径或链接，已拦截' : '未知错误'));
  if (r.dest) {
    const enc = r.filenameEncoding ? `，文件名按 ${r.filenameEncoding.toUpperCase()} 还原` : '';
    const main = `已解压 ${r.files != null ? r.files + ' 个文件' : '内容'}到 ${r.dest}${enc}`;
    
    return r.note ? `${main}；${r.note}` : main;
  }
  if (r.output) {
    const parts = [`已生成 ${r.output}`];
    if (r.volumes) parts.push(`共 ${r.volumes} 个分卷`);
    
    const main = parts.join('，');
    return r.note ? `${main}；${r.note}` : main;
  }
  return r.note || '完成';
}

function jobStatus(j) {
  if (j.state === 'settling') return { text: '等待批次收尾', cls: 'queued' };
  if (j.state === 'interrupted') return { text: '已中断', cls: 'failed' };
  if (j.state === 'committing') return { text: '提交中', cls: 'running' };
  if (j.queued && !j.done) return { text: '排队中', cls: 'queued' };
  if (!j.done && j.passwordPrompt) return { text: '等待密码', cls: 'queued' };
  if (!j.done) return { text: '进行中', cls: 'running' };
  if (j.confirmResolved === 'continued') return { text: '已继续', cls: 'done' };
  if (j.confirmResolved === 'cancelled' || j.cancelled || (j.error && j.error.indexOf('已取消') >= 0)) return { text: '已停止', cls: 'cancelled' };
  if (j.ok && (j.state === 'partial' || j.result?.originalDeleteError || j.result?.nestedPartial || j.result?.partial || j.result?.skipped)) return { text: '部分完成', cls: 'partial' };
  if (j.ok) return { text: '完成', cls: 'done' };
  if (j.needConfirm && j.errorCode !== 'unsafe_archive') return { text: '待确认', cls: 'queued' };
  if (j.needPassword) return { text: '需要密码', cls: 'failed' };
  return { text: '失败', cls: 'failed' };
}

function fmtElapsed(sec) {
  if (!sec && sec !== 0) return '';
  const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
  if (!m) return s + ' 秒';
  return m + ' 分 ' + s + ' 秒';
}

function taskMetaText(j) {
  if (j.state === 'waiting' && j.expiresAt) {
    return '请在 ' + new Date(j.expiresAt * 1000).toLocaleTimeString() + ' 前处理';
  }
  const pct = Math.round(j.progress || 0);
  let s = '';
  if (j.result?.nestedPartial) return '已解开 ' + (j.result.nestedCount || 0) + ' / ' + (j.result.nestedTotal || '—') + ' 个内层包';
  if (j.queued) return '等待执行名额';
  s += pct + '%';
  if (!j.done && j.speedMBps > 0) s += ' · ' + j.speedMBps.toFixed(1) + ' MB/s';
  if (j.started) s += ' · 用时 ' + fmtElapsed(j.elapsed);
  if (j.batchId) s += ' · 批次 ' + j.batchId.slice(-5);
  return s;
}

function renderNestedDetails(row, j) {
  const result = j.result;
  if (!result?.nestedTotal || row.querySelector('.nested-details')) return;
  if (!result.nestedDetails) {
    if (row.querySelector('.load-details')) return;
    const btn = document.createElement('button');
    btn.className = 'ghost load-details';
    btn.textContent = '内层明细 · 解开 ' + (result.nestedCount || 0) + ' / ' + result.nestedTotal + ' · 保留 ' + result.nestedKept;
    btn.onclick = async () => {
      try {
        const r = await api('/api/job?id=' + encodeURIComponent(j.id));
        btn.remove();
        renderNestedDetails(row, r.job);
        const details = row.querySelector('.nested-details');
        if (details) details.open = true;
      } catch (e) { btn.disabled = false; btn.textContent = '重新加载内层明细'; toast('读取内层明细失败: ' + e.message, 'error'); }
    };
    row.querySelector('.task-detail').after(btn);
    return;
  }
  const details = document.createElement('details');
  details.className = 'nested-details';
  const summary = document.createElement('summary');
  const total = result.nestedTotal;
  const shown = result.nestedDetails.length;
  const counts = '解开 ' + (result.nestedCount || 0) + '，保留 ' + (result.nestedKept || 0);
  summary.textContent = '内层解压明细（' + counts + (shown < total ? '，显示 ' + shown + ' / ' + total : '') + '）';
  details.appendChild(summary);
  for (const item of result.nestedDetails) {
    const line = document.createElement('div');
    line.className = 'nested-row';
    const text = document.createElement('span');
    text.textContent = '第 ' + item.depth + ' 层 · ' + item.path + ' · ' + item.reason;
    if (item.state !== 'done') text.className = 'nested-warning';
    line.appendChild(text);
    if (item.token) {
      const retry = document.createElement('button');
      retry.type = 'button';
      retry.className = 'ghost';
      retry.textContent = '单独重试';
      retry.title = '新建任务，自动重命名并保留此压缩包';
      retry.onclick = async () => {
        retry.disabled = true;
        try {
          await api('/api/retry-nested', 'POST', { id: j.id, token: item.token });
          retry.textContent = '已提交';
          startMonitor();
        } catch (e) {
          retry.disabled = false;
          toast('无法重试 ' + e.message, 'error');
        }
      };
      line.appendChild(retry);
    }
    details.appendChild(line);
  }
  row.querySelector('.task-detail').after(details);
}

// 任务行操作按钮（重新输入密码 / 查看并确认 / 重试 / 停止任务 / 删除记录）：全量创建与增量更新共用同一份定义。
const TASK_ACTIONS = {
  retry: {
    cls: 'ghost task-retry', text: '重新输入密码',
    onclick: j => () => retryPasswordJob(j.id, j.kind),
  },
  confirm: {
    cls: 'ghost task-confirm', text: '查看并确认',
    onclick: j => () => showSizeConfirm(j.id, j.error),
  },
  retryFailed: {
    cls: 'ghost task-retry-failed', text: '重试',
    onclick: j => async (ev) => {
      const btn = ev && ev.currentTarget;
      if (btn) btn.disabled = true;
      try {
        const r = await api('/api/job-retry', 'POST', { id: j.id });
        toast(r && r.id ? '任务已重新提交' : '无法重试该任务', r && r.id ? 'success' : 'warning');
        startMonitor();
        await refreshTasks();
      } catch (e) {
        toast('重试失败: ' + e.message, 'error');
      } finally {
        if (btn) btn.disabled = false;
      }
    },
  },
  stop: {
    cls: 'ghost danger task-stop', text: '停止任务',
    onclick: j => {
      let stopping = false;
      return async ev => {
        const btn = ev?.currentTarget;
        if (stopping) return;
        stopping = true;
        if (btn) { btn.disabled = true; btn.textContent = '停止中…'; }
        try {
          const r = await api('/api/cancel', 'POST', { id: j.id });
          toast(r && r.cancelled ? '已请求停止' : '任务不存在或已结束', r && r.cancelled ? 'success' : 'info');
          await refreshTasks();
        } catch (e) { toast('停止失败: ' + e.message, 'error'); }
        finally {
          stopping = false;
          if (btn) { btn.disabled = false; btn.textContent = '停止任务'; }
        }
      };
    },
  },
  remove: {
    cls: 'ghost danger task-remove', text: '删除记录',
    onclick: j => async (ev) => {
      const btn = ev && ev.currentTarget;
      if (btn?.disabled) return;
      if (btn) btn.disabled = true;
      try {
        if (!j.done) {
          // 进行中的任务：先确认，删除记录会同时停止任务。
          const ok = await confirmDialog('任务尚未结束，删除记录将停止该任务，是否继续？',
            { title: '删除任务记录', action: '停止并删除', danger: true });
          if (!ok) return;
        }
        const r = await api('/api/job-delete', 'POST', { id: j.id });
        toast(r && r.removed ? '记录已删除' : '已请求停止，任务结束后自动移除记录', 'success');
        await refreshTasks();
      } catch (e) {
        toast('删除失败: ' + e.message, 'error');
      } finally {
        if (btn) btn.disabled = false;
      }
    },
  },
};
function canRetryFailed(j) {
  return !!(j.done && !j.ok && j.retryable && !j.needPassword && !j.needConfirm && !j.cancelled);
}
function makeTaskAction(kind, j) {
  const def = TASK_ACTIONS[kind];
  const btn = document.createElement('button');
  btn.className = def.cls; btn.type = 'button'; btn.textContent = def.text;
  btn.onclick = def.onclick(j);
  return btn;
}

function taskFolder(j) {
  // 解压返回实际落盘目录，压缩返回成品文件名。其他任务的 output 可能是命令日志。
  const {dest, output} = j.result || {};
  if (j.kind === 'extract' && dest?.startsWith('/')) return dest;
  if (j.kind === 'archive' && output?.startsWith('/')) return parentPath(output) || '/';
  return '';
}

async function openTaskFolder(button, folder) {
  if (button.disabled) return;
  if (app.isStandaloneWeb || typeof app.openFileManager !== 'function') {
    toast('请在飞牛中打开文件管理器，目录为 ' + folder);
    return;
  }
  button.disabled = true;
  try {
    const res = await app.openFileManager(folder);
    if (res === false || res?.code != null && res.code !== 0 || res?.success === false)
      throw Error(res?.msg || res?.message || '飞牛未能打开该目录');
  } catch (e) {
    toast(grantUnavailable(e) ? '当前飞牛版本不支持打开文件管理器' :
      '无法打开文件夹，' + (e?.msg || e?.message || '请检查目录和访问权限'));
  } finally {
    button.disabled = false;
  }
}

function clampProgress(value) {
  return Math.max(0, Math.min(100, Math.round(Number(value) || 0)));
}

function taskRow(j, expanded) {
  const st = jobStatus(j);
  const progress = clampProgress(j.progress);
  const row = document.createElement('div');
  row.className = 'task-row ' + st.cls + (expanded ? ' expanded' : '');
  row.dataset.id = j.id;

  const head = document.createElement('div');
  head.className = 'task-row-head';
  const title = document.createElement('span');
  title.className = 'task-name';
  title.textContent = j.title || j.kind;
  const status = document.createElement('span');
  status.className = 'task-status ' + st.cls;
  status.textContent = st.text;
  head.append(title, status);

  const bar = document.createElement('div');
  bar.className = 'progress task-bar';
  bar.setAttribute('role', 'progressbar');
  bar.setAttribute('aria-label', (j.title || '任务') + ' 进度');
  bar.setAttribute('aria-valuemin', '0');
  bar.setAttribute('aria-valuemax', '100');
  bar.setAttribute('aria-valuenow', String(progress));
  const fill = document.createElement('div');
  fill.className = 'task-fill' + (j.cancelled ? ' cancelled' : '');
  fill.style.width = progress + '%';
  bar.appendChild(fill);

  const meta = document.createElement('div');
  meta.className = 'task-meta muted';
  meta.textContent = taskMetaText(j);

  const detail = document.createElement('div');
  detail.className = 'task-detail';
  detail.textContent = describe(j);

  const actions = document.createElement('div');
  actions.className = 'task-actions';
  const logToggle = document.createElement('button');
  logToggle.className = 'ghost'; logToggle.type = 'button';
  logToggle.textContent = row.classList.contains('expanded') ? '收起输出' : '查看输出';
  logToggle.onclick = async () => {
    const expanded = row.classList.toggle('expanded');
    logToggle.textContent = expanded ? '收起输出' : '查看输出';
    if (expanded) await loadTaskLog(row, j.id);
    if (expanded) { const pre = row.querySelector('.task-console'); if (pre) pre.scrollTop = pre.scrollHeight; }
  };
  actions.appendChild(logToggle);
  const folder = taskFolder(j);
  if (folder) {
    const open = document.createElement('button');
    open.type = 'button'; open.className = 'ghost open-folder';
    open.textContent = '打开文件夹'; open.title = folder;
    open.onclick = () => openTaskFolder(open, folder);
    actions.appendChild(open);
  }
  // 轮询只回末尾日志，复制时才取完整
  const copy = document.createElement('button');
  copy.className = 'ghost copy-output'; copy.type = 'button';
  copy.textContent = '复制输出';
  copy.onclick = async () => {
    let text = '';
    try {
      const r = await api('/api/job/log?id=' + encodeURIComponent(j.id));
      if (r && Array.isArray(r.log) && r.log.length) text = formatLogSizes(r.log.join('\n'));
    } catch (e) {  }
    if (!text) {
      const pre = row.querySelector('.task-console');
      text = (pre ? pre.textContent : '') || j.error || '';
    }
    if (text === '暂无输出') text = '';
    if (!text) { toast('暂无可复制的输出'); return; }
    copyText(text).then(() => toast('输出已复制')).catch(() => toast('复制失败，请长按输出内容手动复制'));
  };
  actions.appendChild(copy);
  if (j.done && j.needPassword && !j.ok) actions.appendChild(makeTaskAction('retry', j));
  if (j.done && j.needConfirm && !j.ok && j.errorCode !== 'unsafe_archive') actions.appendChild(makeTaskAction('confirm', j));
  if (canRetryFailed(j)) actions.appendChild(makeTaskAction('retryFailed', j));
  if (j.queued && !j.done) {
    const first = document.createElement('button');
    first.className = 'ghost task-first'; first.type = 'button'; first.textContent = '优先执行';
    first.onclick = async () => {
      if (first.disabled) return;
      first.disabled = true;
      try { const r = await api('/api/prioritize','POST',{id:j.id}); toast(r.moved ? '已移至队首' : '任务已启动', 'success'); await refreshTasks(); }
      catch(e) { toast('调整顺序失败: ' + e.message, 'error'); }
      finally { first.disabled = false; }
    };
    actions.appendChild(first);
  }
  if (!j.done) actions.appendChild(makeTaskAction('stop', j));
  actions.appendChild(makeTaskAction('remove', j));

  const console_ = document.createElement('pre');
  console_.className = 'task-console';
  console_.textContent = jobLogText(j);

  row.append(head, bar, meta, detail, actions, console_);
  renderNestedDetails(row, j);
  return row;
}

// 只更新变化部分，保留展开态/滚动位/焦点
function updateTaskRow(row, j) {
  const st = jobStatus(j);
  const progress = clampProgress(j.progress);
  row.className = 'task-row ' + st.cls + (row.classList.contains('expanded') ? ' expanded' : '');
  const status = row.querySelector('.task-status');
  if (status && (status.className !== 'task-status ' + st.cls || status.textContent !== st.text)) {
    status.className = 'task-status ' + st.cls; status.textContent = st.text;
  }
  const fill = row.querySelector('.task-fill');
  if (fill) {
    fill.className = 'task-fill' + (j.cancelled ? ' cancelled' : '');
    fill.style.width = progress + '%';
  }
  const progressBar = row.querySelector('.progress');
  if (progressBar?.setAttribute) progressBar.setAttribute('aria-valuenow', String(progress));
  const meta = row.querySelector('.task-meta');
  if (meta) {
    const t = taskMetaText(j);
    if (meta.textContent !== t) meta.textContent = t;
  }
  const detail = row.querySelector('.task-detail');
  if (detail) { const t = describe(j); if (detail.textContent !== t) detail.textContent = t; }
  renderNestedDetails(row, j);
  const actions = row.querySelector('.task-actions');
  if (actions) {
    if (!j.queued) actions.querySelector('.task-first')?.remove();
    // 增量同步：按需增删按钮；重试/确认/停止插在删除记录之前，删除记录始终保留。
    for (const [kind, want] of [
      ['retry', !!(j.done && j.needPassword && !j.ok)],
      ['confirm', !!(j.done && j.needConfirm && !j.ok && j.errorCode !== 'unsafe_archive')],
      ['retryFailed', canRetryFailed(j)],
      ['stop', !j.done],
    ]) {
      const sel = '.' + TASK_ACTIONS[kind].cls.split(' ').pop();
      const existing = actions.querySelector(sel);
      if (want && !existing) {
        const btn = makeTaskAction(kind, j);
        const later = actions.querySelector(kind === 'stop' ? '.task-remove' : '.task-stop, .task-remove');
        if (later && later !== btn) actions.insertBefore(btn, later); else actions.appendChild(btn);
      } else if (!want && existing) {
        existing.remove();
      }
    }
    if (!actions.querySelector('.task-remove')) actions.appendChild(makeTaskAction('remove', j));
  }
  if (!j.done && row.classList.contains('expanded')) loadTaskLog(row, j.id);
}

const taskLogFetchAt = new WeakMap();
const taskLogText = new WeakMap();
const taskLogSeq = new WeakMap();
const taskLogErrorAt = new WeakMap();
async function loadTaskLog(row, id) {
  if (row.dataset.loading || row.isConnected === false) return;
  const now = Date.now();
  if (now - (taskLogFetchAt.get(row) || 0) < 1500) return;
  taskLogFetchAt.set(row, now);
  const seq = (taskLogSeq.get(row) || 0) + 1;
  taskLogSeq.set(row, seq);
  row.dataset.loading = '1';
  try {
    const r = await api('/api/job/log?id=' + encodeURIComponent(id));
    if (taskLogSeq.get(row) !== seq || row.isConnected === false) return;
    const pre = row.querySelector('.task-console');
    const text = jobLogText(r);
    if (taskLogText.get(row) === text) return;
    taskLogText.set(row, text);
    const follow = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 24;
    pre.textContent = text;
    if (follow) pre.scrollTop = pre.scrollHeight;
  } catch (e) {
    if (taskLogSeq.get(row) === seq && now - (taskLogErrorAt.get(row) || 0) > 10000) {
      taskLogErrorAt.set(row, now);
      toast('读取任务输出失败: ' + e.message, 'warning');
    }
  } finally {
    if (taskLogSeq.get(row) === seq) delete row.dataset.loading;
  }
}

const historyRows = new Map();
let historyLimit = 40;
let batchTotals = {};
const collapsedBatches = new Set();
function category(j) {
  if (j.state === 'settling') return 'running';
  if (j.passwordPrompt || j.needPassword || j.needConfirm || j.state === 'partial' || j.result?.originalDeleteError || j.result?.nestedPartial ||
      j.result?.partial || j.result?.skipped || (j.done && !j.ok && !j.cancelled && !j.confirmResolved)) return 'attention';
  return j.done ? 'ended' : 'running';
}
function drawTaskList(list, jobs) {
  const filter = $('task-filter').value;
  const order = ['attention','running','ended'];
  const totals = order.map(k => jobs.filter(j => category(j) === k).length);
  $('task-totals').textContent = '待处理 ' + totals[0] + ' · 执行中与排队 ' + totals[1] + ' · 已结束 ' + totals[2];
  const sorted = [...jobs].sort((a,b) => order.indexOf(category(a)) - order.indexOf(category(b)) || b.started - a.started);
  const elements = new Map([...list.children].map(r => [r.dataset.id,r]));
  const groups = new Map();
  for (const j of sorted) {
    if (filter === 'retryable' ? !j.retryable : filter && category(j) !== filter) continue;
    const id = j.batchId || j.id;
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(j);
  }
  let anchor = list.firstChild;
  function place(row,id) {
    elements.delete(id);
    row.dataset.id = id;
    if (anchor !== row) list.insertBefore(row,anchor);
    anchor = row.nextSibling;
  }
  for (const [id, rows] of groups) {
    const total = batchTotals[id];
    if (rows.length > 1 || total?.total > 1) {
      const key = 'batch-' + id;
      const btn = elements.get(key) || document.createElement('button');
      btn.className = 'ghost batch-group';
      btn.type = 'button';
      btn.setAttribute('aria-expanded', String(!collapsedBatches.has(id)));
      btn.textContent = '批次 ' + id.slice(-5) +
        ' · 已结束 ' + (total?.done ?? rows.filter(j => j.done).length) + ' / ' + (total?.total ?? rows.length) + ' · 待处理 ' + rows.filter(j => category(j) === 'attention').length +
        (collapsedBatches.has(id) ? ' · 展开' : ' · 收起');
      btn.onclick = () => {
        if (collapsedBatches.has(id)) collapsedBatches.delete(id); else collapsedBatches.add(id);
        drawTaskList(list,jobs);
      };
      place(btn,key);
      const pending = rows.filter(j => !j.done);
      if (pending.length) {
        const stopKey = 'stop-' + id;
        const stop = elements.get(stopKey) || document.createElement('button');
        stop.className = 'ghost danger batch-stop';
        stop.textContent = '停止本组 ' + pending.length + ' 项';
        stop.onclick = async () => {
          if (!(await confirmDialog('停止当前组的 ' + pending.length + ' 个未结束任务？',
            { title: '停止任务', action: '停止', danger: true }))) return;
          stop.disabled = true;
          let failed = 0;
          for (const j of pending) {
            try { await api('/api/cancel','POST',{id:j.id}); }
            catch { failed++; }
          }
          stop.disabled = false;
          if (failed) toast(failed + ' 个任务停止失败，请检查任务状态');
          refreshTasks(true);
        };
        place(stop,stopKey);
      }
      if (collapsedBatches.has(id)) continue;
    }
    for (const j of rows) {
      let row = elements.get(j.id);
      if (!row) row = taskRow(j,false);
      else if (row.dataset.done !== String(j.done) || (row.dataset.state === 'settling' && j.state !== 'settling')) {
        const fresh = taskRow(j,row.classList.contains('expanded'));
        row.replaceWith(fresh);
        if (anchor === row) anchor = fresh;
        row = fresh;
        if (row.classList.contains('expanded')) loadTaskLog(row,j.id);
      } else if (!j.clearable) updateTaskRow(row,j);
      row.dataset.done = String(j.done);
      row.dataset.state = j.state || '';
      place(row,j.id);
    }
  }
  for (const row of elements.values()) row.remove();
  const empty = $('tasks-empty');
  if (empty) {
    empty.hidden = list.children.length > 0;
    empty.textContent = jobs.length ? '当前筛选条件下没有任务，可切换上方筛选查看其他任务。' :
      '还没有任务。开始解压或压缩后，进度会显示在这里。';
  }
}
$('task-filter').onchange = () => refreshTasks(true);
$('task-more').onclick = () => {
  if (historyLimit >= 200) { toast('最多显示最近 200 条任务', 'info'); return; }
  historyLimit = Math.min(200, historyLimit + 40);
  $('task-more').title = historyLimit >= 200 ? '最多显示最近 200 条任务' : '';
  refreshTasks(true);
};

// 在途请求共享同一 Promise；仅用户主动操作登记尾随刷新，经 scheduleMonitor 排队补发
let jobsRefreshAgain = false;
function refreshTasks(fromUser = false) {
  if (jobsInFlight) {
    if (fromUser) jobsRefreshAgain = true;
    return jobsInFlightPromise;
  }
  jobsInFlight = true;
  jobsInFlightPromise = runRefreshTasks();
  return jobsInFlightPromise;
}
async function runRefreshTasks() {
  try {
    // 请求发出后才提交的新任务可能不在本次响应中，必须保留其密码重试参数。
    const tracked = [...jobParams.keys()];
    // 已缓存的可清除历史记录全部放入 since，避免超过 60 条的部分每次轮询重复全量下发
    const since = [...historyRows.keys()].slice(0, Math.min(200, historyLimit)).join(',');
    const revision = downloadRevision;
    const snapshot = activeTab === 'tasks' ? '&downloads=' + encodeURIComponent(revision) : '';
    const r = await api('/api/jobs?compact=1&limit=' + historyLimit + '&since=' + since + snapshot, 'GET', null, 20000);
    if (r.downloads && !downloadBusy && revision === downloadRevision) renderDownloads(r.downloads);
    batchTotals = r.batches || {};
    setStatus(true, '');
    const changed = new Map((r.jobs || []).map(j => [j.id,j]));
    const jobs = r.ids ? r.ids.map(id => changed.get(id) || historyRows.get(id)).filter(Boolean) : [...changed.values()];
    historyRows.clear();
    for (const j of jobs) if (j.clearable) historyRows.set(j.id,j);
    $('task-more').hidden = !r.more;
    $('task-more').title = historyLimit >= 200 ? '最多显示最近 200 条任务' : '';
    const active = jobs.filter(j => !j.done || j.state === 'settling').length;
    const badge = $('task-badge');
    badge.hidden = active === 0;
    badge.textContent = active;
    $('tasks-empty').hidden = jobs.length > 0;
    const qi = $('queue-info');
    if (qi) {
      
      const parts = [];
      if (r.max) parts.push('重任务上限 ' + r.max + ' · 当前生效 ' + (r.effectiveMax ?? r.max));
      if (r.lightMax) parts.push('轻任务并发 ' + r.lightMax);
      qi.textContent = parts.length
        ? `· ${parts.join('/')}${r.queued ? ' · 排队 ' + r.queued : ''}`
        : '';
    }
    
    const ph = $('parallel-hint');
    if (ph) {
      const activeCount = (r.running || 0) + (r.lightRunning || 0);
      const waiting = jobs.filter(j => j.passwordPrompt || j.needPassword || j.needConfirm).length;
      ph.textContent = '全局运行 ' + activeCount + ' · 列表与预检 ' + (r.syncRunning || 0) + ' · 本账号等待输入 ' + waiting;
    }
    const pl = $('parallel-limit');
    if (pl) {
      pl.disabled = cfg?.canSetParallel === false;
      pl.title = pl.disabled ? '只有飞牛管理员可以修改全局并发' : '';
    }
    if (pl && r.max) {
      if (Number(pl.value) !== r.max) {
        // 仅下拉存在该选项时赋值，否则空串被后端当成 0
        if ([...pl.options].some(o => Number(o.value) === r.max)) pl.value = String(r.max);
      }
      if (pl.dataset) pl.dataset.confirmedValue = String(r.max);
    }
    const list = $('task-list');
    // 后端只留 JOB_MAX 个任务，同步清理参数
    const liveIds = new Set(jobs.map(j => j.id));
    for (const key of tracked) if (!liveIds.has(key)) jobParams.delete(key);

    drawTaskList(list, jobs);

    for (const j of jobs) {
      if (!j.done) handleActiveJobPrompt(j);
      if (j.done && !seenJobs.has(j.id)) {
        // 等待批次收尾的任务先跳过，收尾完成后进入终态提示
        if (j.state === 'settling') continue;
        // 服务端按任务 id 封存参数，待密码/待确认任务即使首刷也要弹框，不依赖本会话 jobParams
        if (j.needPassword && !j.ok) {
          rememberJob(j.id);
          // 仅当缓存密码属于本任务包才清，否则会清空用户另一个包的密码
          const taskPath = j.path || '';
          if (!sessionPasswordPath || sessionPasswordPath === taskPath) clearSessionPassword();
          askPassword(j.error || '重新输入该任务的密码', (pwd, encoding) => {
            submitRetryPassword(j.id, pwd, encoding);
          }, passwordModeForEndpoint(j.kind));
        } else if (j.needConfirm && !j.ok && j.errorCode !== 'unsafe_archive') {
          rememberJob(j.id);
          showSizeConfirm(j.id, j.error);
        } else if (firstTaskSync && !jobParams.has(j.id)) {
          // 仅跳过首刷时的普通历史任务提示
          rememberJob(j.id);
        } else {
          rememberJob(j.id);
          toast(j.ok ? '任务' + jobStatus(j).text + ' · ' + (j.title || j.kind) : (j.cancelled ? '任务已停止' : '任务失败: ' + (j.error || (j.errorCode === 'unsafe_archive' ? '压缩包含不安全的路径或链接，已拦截' : ''))));
        }
      }
    }
    firstTaskSync = false;   
    return jobs;
  } catch (e) {
    setStatus(false, '任务监测连接失败: ' + e.message);
    return null;
  } finally {
    jobsInFlight = false;
    jobsInFlightPromise = null;
    if (jobsRefreshAgain) {
      jobsRefreshAgain = false;
      if (monitorRunning) scheduleMonitor(0);
      else refreshTasks();
    }
  }
}

// 密码重试由服务端按任务 id 取封存参数并新建单任务，不再依赖本会话 jobParams 或整批重提
async function submitRetryPassword(id, pwd, encoding) {
  try {
    const r = await api('/api/retry-password', 'POST', {
      id, password: pwd, passwordEncoding: encoding || ''
    });
    if (r && r.path && (!sessionPasswordPath || sessionPasswordPath === r.path)) {
      setSessionPassword(pwd, encoding || '', r.path);
    }
    // 新任务不登记 seenJobs：若密码仍错，下一次轮询仍会弹出输入框
    startMonitor();
    return r;
  } catch (e) {
    toast('重新提交密码失败: ' + e.message);
    refreshTasks();
    return null;
  }
}

function retryPasswordJob(id, kind) {
  askPassword('重新输入该任务的密码', (pwd, encoding) => {
    submitRetryPassword(id, pwd, encoding);
  }, passwordModeForEndpoint(kind), null);
}

// 服务端按 id 存参数，前端重开后仍可处理，不依赖 jobParams

async function resolveSizeConfirm(id, action) {
  rememberJob(id);   // 立即登记，避免请求返回前轮询重复弹窗
  try {
    const r = await api('/api/resolve-confirm', 'POST', { id, action });
    // 继续后的新任务不登记 seenJobs，否则它首次需要密码时不会弹框
    if (action === 'continued' && r.id) { startMonitor(); }
    refreshTasks(true);
    if (action === 'cancelled') toast('已取消解压');
  } catch (e) {
    toast('处理失败: ' + e.message);
  }
}
function showSizeConfirm(id, message) {
  showConfirm(message || '该任务解压体积超过上限，是否继续解压？',
    () => resolveSizeConfirm(id, 'continued'), {
      title: '体积超限提醒', action: '继续解压', cancel: '取消解压',
      hint: '体积上限不再拦截，压缩比异常和不安全路径仍会拦截；请确认磁盘空间充足。',
      onCancel: () => resolveSizeConfirm(id, 'cancelled')
    });
}

function anyActiveJobs(jobs) {
  if (!jobs) return true;   
  return jobs.some(j => !j.done || j.state === 'settling');
}
function stopMonitor() {
  monitorRunning = false;
  monitorKick = false;
  monitorScheduleGen++;
  clearTimeout(monitorTimer); monitorTimer = null;
}
function scheduleMonitor(delay) {
  monitorScheduleGen++;
  clearTimeout(monitorTimer);
  monitorTimer = setTimeout(monitorTick, delay);
}
// 空闲/后台逐级退避到5s，失败指数退避到30s，别一直空转
async function monitorTick() {
  monitorTimer = null;
  if (!monitorRunning) return;
  if (document.hidden) { scheduleMonitor(Math.max(monitorDelay, 3000)); return; }
  const gen = monitorScheduleGen;
  let jobs = null;
  try {
    jobs = await refreshTasks();
  } catch (e) {
    jobs = null;
    setStatus(false, '任务监测连接失败: ' + e.message);
  }
  if (!monitorRunning || monitorScheduleGen !== gen) return;
  if (!jobs) {
    monitorDelay = Math.min(Math.max(monitorDelay || 1200, 1200) * 2, 30000);
    scheduleMonitor(monitorDelay);
    return;
  }
  const idle = !anyActiveJobs(jobs);
  // 请求在飞期间启动过新任务：即使旧响应显示空闲，也不能停轮询。
  if (idle && activeTab !== 'tasks' && !monitorKick) { stopMonitor(); return; }
  monitorKick = false;
  monitorDelay = idle ? Math.min(monitorDelay * 2, 5000) : POLL_ACTIVE_MS;
  scheduleMonitor(monitorDelay);
}
document.addEventListener('visibilitychange', () => {
  if (!monitorRunning) return;
  if (document.hidden) {
    clearTimeout(monitorTimer);
    monitorTimer = null;
    monitorScheduleGen++;
  } else {
    monitorDelay = POLL_ACTIVE_MS;
    scheduleMonitor(300);
  }
});
function startMonitor(skipRefresh) {
  if (monitorRunning) {
    // 新任务要尽快反映，把退避定时器拨回活跃间隔
    monitorDelay = POLL_ACTIVE_MS;
    monitorKick = true;
    if (monitorTimer != null) scheduleMonitor(POLL_ACTIVE_MS);
    return;
  }
  monitorRunning = true;
  monitorDelay = POLL_ACTIVE_MS;
  if (!skipRefresh) refreshTasks();
  scheduleMonitor(monitorDelay);
}

// —— 提交幂等键：仅内存保存“结果未知”的提交，超时/断网重试同 payload 时复用，成功后清理 ——
const SUBMIT_ID_TTL_MS = 10 * 60 * 1000;
const SUBMIT_ID_MAX = 128;
const pendingSubmitIds = new Map();

function stableSubmitText(value) {
  if (value === null || typeof value !== 'object') {
    return JSON.stringify(value === undefined ? null : value);
  }
  if (Array.isArray(value)) return '[' + value.map(stableSubmitText).join(',') + ']';
  return '{' + Object.keys(value).filter(k => value[k] !== undefined).sort()
    .map(k => JSON.stringify(k) + ':' + stableSubmitText(value[k])).join(',') + '}';
}

// 只把指纹放入内存键，避免密码等 payload 原文滞留在键里。
function submitPayloadFingerprint(value) {
  const text = stableSubmitText(value);
  let h1 = 0x811c9dc5, h2 = 0x9e3779b9;
  for (let i = 0; i < text.length; i++) {
    const c = text.charCodeAt(i);
    h1 = Math.imul(h1 ^ c, 0x01000193) >>> 0;
    h2 = Math.imul(h2 ^ c, 0x85ebca6b) >>> 0;
  }
  return h1.toString(16) + h2.toString(16);
}

function newClientRequestId() {
  if (typeof crypto !== 'undefined' && crypto && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'req_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 12);
}

function clientRequestIdFor(endpoint, body) {
  const now = Date.now();
  for (const [k, v] of pendingSubmitIds) {
    if (now - v.ts > SUBMIT_ID_TTL_MS) pendingSubmitIds.delete(k);
  }
  const key = String(endpoint) + '|' + submitPayloadFingerprint(body);
  const hit = pendingSubmitIds.get(key);
  if (hit) return {key, id: hit.id};
  const id = newClientRequestId();
  pendingSubmitIds.set(key, {id, ts: now});
  while (pendingSubmitIds.size > SUBMIT_ID_MAX) {
    pendingSubmitIds.delete(pendingSubmitIds.keys().next().value);
  }
  return {key, id};
}

function clearClientRequestId(key) {
  pendingSubmitIds.delete(key);
}

async function startJob(endpoint, payload, title, onSubmitted) {
  const body = Object.assign({}, payload, { title });
  const submitReq = clientRequestIdFor(endpoint, body);
  body.clientRequestId = submitReq.id;
  try {
    const r = await api(endpoint, 'POST', body);
    clearClientRequestId(submitReq.key);
    if (r.id) {
      jobParams.set(r.id, { endpoint, payload: {path: payload.path}, title });
      startMonitor();  // 内部会首次 refreshTasks，勿再重复轮询
      if (typeof onSubmitted === 'function') onSubmitted();
    }
    return r.id || null;
  } catch (e) {
    if (e.needPassword) {
      clearClientRequestId(submitReq.key);
      const bindPath = (payload && (payload.path || (payload.paths && payload.paths[0]))) || '';
      if (!sessionPasswordPath || sessionPasswordPath === bindPath) clearSessionPassword();
      askPassword(e.message, (pwd, encoding) => {
        
        setSessionPassword(pwd, encoding, bindPath);
        startJob(endpoint, withPassword(payload, pwd, encoding), title, onSubmitted);
      }, passwordModeForEndpoint(endpoint), () => toast('已取消，本次任务未提交'));
      return null;
    }
    if (isUncertainSubmitError(e)) {
      // 超时/断网时服务端可能已受理，只刷新确认，绝不自动重发 POST；保留幂等键供用户重试时复用。
      toast('任务可能已进入队列，请先到任务页确认，避免重复创建', 'warning');
      try { Promise.resolve(refreshTasks()).catch(() => {}); } catch (_) {}
      return null;
    }
    clearClientRequestId(submitReq.key);
    toast('启动失败: ' + (e.message || (e.errorCode === 'unsafe_archive' ? '压缩包含不安全的路径或链接，已拦截' : '')), 'error');
    return null;
  }
}

// 只认 api 层 networkError 标记或超时/断网文案（含 Safari Load failed），避免把下游 onSubmitted 抛出的 TypeError/AbortError 误判为已受理。
function isUncertainSubmitError(e) {
  if (!e || e.status || e.needPassword) return false;
  if (e.networkError === true) return true;
  return /超时|无法连接|断网|Failed to fetch|Load failed|NetworkError/i.test(String(e.message || ''));
}


// webview 恢复勾选不触发 change，故主动复位：覆盖默认关，自动重命名默认开。
$('btn-list').onclick = () => onExtractPrimary();
$('codepage').onchange = () => {
  const paths = extractSelection();
  // 批量改编码不能走单路径 /api/list，清空列表让用户重新批量解压
  if (paths.length >= 2) { invalidateListing(); return; }
  if (paths.length === 1) doList();
};


let recoveryRequest, recoveryInFlight = false, recoveryNotifyPending = false;
async function loadRecoveries(notify = false) {
  // 启动初始化与切页可能同时触发，合并为一次在途请求；后到的 notify 复用同批结果提示
  if (recoveryInFlight) {
    if (notify) recoveryNotifyPending = true;
    return;
  }
  recoveryInFlight = true;
  recoveryNotifyPending = recoveryNotifyPending || notify;
  const request = recoveryRequest = {};
  try {
    const {items = []} = await api('/api/recoveries');
    if (request !== recoveryRequest) return;
    $('recoveries').hidden = !items.length;
    const list = $('restore-list');
    list.replaceChildren();
    for (const item of items) {
      const btn = document.createElement('button');
      btn.className = 'ghost';
      btn.textContent = '核对 ' + item.count + ' 个旧文件 · ' + item.folder;
      btn.onclick = () => showConfirm('原位置已有文件时将另存为“.恢复”副本。\n' +
        (item.count > item.paths.length ? '仅列前 20 项，将恢复全部 ' + item.count + ' 项。\n' : '') +
        item.paths.join('\n'), async () => {
          btn.disabled = true;
          try {
            const r = await api('/api/recover','POST',{id:item.id},120000);
            showAlert('已恢复 ' + r.paths.length + ' 个旧文件',r.paths.slice(0,100).join('\n'));
          } catch (e) { showAlert('恢复未完成', e.message); }
          finally { loadRecoveries(); }
        }, { title: '核对恢复清单', action: '恢复旧文件' });
      list.appendChild(btn);
    }
    if (items.length && (notify || recoveryNotifyPending)) toast('发现待恢复的旧文件，请在任务页核对');
  } catch (e) { toast('无法检查待恢复文件: ' + e.message, 'warning'); }
  finally { recoveryInFlight = false; recoveryNotifyPending = false; }
}

// —— 职责：解压/压缩表单、格式选项与卷预设 ——
function onceOptions() {
  if (!$('once-recursive').dataset.ready) return {};
  return {recursiveExtract: $('once-recursive').checked, cleanupNested: $('once-clean').checked,
    detectHiddenArchives: $('once-hidden').checked, keepHiddenCarriers: $('once-carriers').checked,
    protectResources: $('once-protect-resources').checked, pairVolumes: $('once-pair-volumes').checked,
    keepOriginal: $('once-keep').checked};
}
let extracting = false;
let archiving = false;
let openingArchive = false;
async function startExtractNow(automatic = false) {
  if (extracting || batchExtracting) {
    if (automatic) { setAutoStartPending(currentExtractPath()); toast('当前有任务进行中，请稍后手动开始'); }
    return;
  }
  if ((listing?.paged ? listing.empty : listing?.selectAll === false && !listing.selected?.size) && extractSelection().length === 1) return;
  if (!automatic && extractSelection().length >= 2) return onBatchExtract();
  const path = currentExtractPath();
  if (!path) { toast('请先打开一个压缩包'); return; }
  const originalListing = listing;
  extracting = true;
  syncExtractMode();
  const dest = $('extract-dest').value.trim();
  const options = onceOptions();
  try {
    if (cfg?.canRequestAccess) {
      const remove = !options.keepOriginal && listing?.selectAll;
      if (!await ensureExtractAccess([path], dest, remove)) return;
      if (extractSelection().length !== 1 || currentExtractPath() !== path || listing !== originalListing ||
          dest !== $('extract-dest').value.trim() || options.keepOriginal !== onceOptions().keepOriginal) {
        toast('来源或选项已变化，请重新提交'); return;
      }
    }
    try {
      const probe = await api('/api/probe', 'POST', { path });
      // 后缀兜底仅表尝试，读不出会明确失败
      if (probe && probe.notice) toast(probe.notice);
      // 探测期间换包或改为多选，不能再按原路径提交全量解压。
      if (extractSelection().length !== 1 || path !== currentExtractPath() || listing !== originalListing) return;
      if (automatic && (probe.fromSuffix || listing?.path !== path || $('panel-extract').hidden
          || listing.fromSuffix || cfg?.settings?.autoStartFromOpen !== true)) return;
    } catch (e) {
      showAlert('无法解压', e.message + '。已中止操作。');
      return;
    }
    // 成员必须属当前路径，否则会全量解压
    const cached = cachedPasswordFor(path);
    if (listing?.paged && listing.empty) return;
    const sel = (listing && !listing.paged && listing.path === path && !listing.selectAll) ? listing.selected : null;
    const members = sel
      ? (sel instanceof Set ? (sel.size ? [...sel] : null) : (sel.length ? sel : null))
      : null;
    if (sel && !members) { toast('请选择要解压的文件'); return; }
    const payload = {
      path, dest: dest || null,
      codepage: $('codepage').value, overwrite: $('policy').value === 'overwrite',
      autoRename: $('policy').value !== 'skip' && $('policy').value !== 'overwrite', options,
      threads: Number($('ex-threads').value), members,
      password: cached.password,
      passwordEncoding: cached.passwordEncoding
    };
    if (listing?.paged && listing.path === path) {
      delete payload.members;
      Object.assign(payload, pageSelection());
    }
    if (members && listing.listingId) {
      const included = [], excluded = [];
      listing.entries.forEach((e, i) => {
        if (e.Folder) return;
        const name = entryShownPath(e).split('/').filter(p => p && p !== '.').join('/');
        (sel.has(name) ? included : excluded).push(i);
      });
      if (!included.length) { toast('选择已过期，请重新打开'); return; }
      const exclude = excluded.length < included.length;
      payload.selection = { id: listing.listingId, ids: exclude ? excluded : included, exclude };
      delete payload.members;
    }
    // 等任务启动再复位，避免探测间隙重复点击起第二个任务；提交成功后切到任务页查看进度。
    await startJob('/api/extract', payload, '解压 ' + path.split('/').pop(), () => showTab('tasks'));
  } finally {
    extracting = false;
    syncExtractMode();
  }
}
$('btn-extract').onclick = () => startExtractNow();

// 浏览选入的包只留在 chip 里（显示文件名），输入框只放手输的路径
let extractPicked = [];
function extractTyped() {
  return normalizePathList($('open-path').value);
}
function extractSelection() {
  // 手输路径优先，刚输入的那个包才排在第一位（打开/解压按它走）
  return mergePaths(extractTyped(), extractPicked);
}
// 单包操作（打开/解压/探测）都取第一个，与 chips 顺序一致
function currentExtractPath() {
  return extractSelection()[0] || '';
}
function addExtractPicked(paths) {
  extractPicked = mergePaths(extractPicked, paths);
}
function removeExtractAt(i) {
  const list = extractSelection();
  const removed = list[i];
  list.splice(i, 1);
  const typed = extractTyped();
  extractPicked = list.filter(p => !typed.includes(p));
  $('open-path').value = typed.filter(p => list.includes(p)).join('\n');
  if (removed) {
    delete sourceStats[removed];
    extractStatKey = '';
  }
  invalidateListing();
}

function renderExtractChips() {
  renderChips('extract-chips', extractSelection(), true, removeExtractAt);
  loadExtractStats();   
  syncExtractMode();
}


function syncListCardMode() {
  const card = $('list-card');
  if (!card) return;
  const batch = extractSelection().length >= 2;
  card.classList.toggle('batch-mode', batch);
  card.hidden = batch ? false : !listing;
  if (batch) $('sel-count').textContent = extractSelection().length + ' 个压缩包';
  if (typeof updateDestination === 'function') updateDestination();
}
function selectedExtractBytes() {
  if (!listing) return 0;
  if (listing.selectAll) return totalExtractSize();
  let size = 0;
  for (const p of listing.selected || []) size += treeNodes.get(p)?._size || 0;
  return size;
}
function syncExtractMode() {
  const n = extractSelection().length;
  const typedN = extractTyped().length;
  const pickedN = extractPicked.length;
  const btn = $('btn-list');
  const exBtn = $('btn-extract');
  syncListCardMode();
  // 「打开」只服务单个包：手输路径有内容，或已选列表恰好一个包；多选时走下方「批量解压」
  const canOpen = typedN > 0 || pickedN === 1;
  if (btn) {
    const busy = listingBusy || openingArchive;
    btn.textContent = busy ? '正在打开…' : '打开';
    btn.disabled = !canOpen || busy || extracting || batchExtracting;
    btn.title = !canOpen && pickedN >= 2 ? '已选多个包，请在下方点「批量解压」' : '';
  }
  if (exBtn) {
    const pagedChosen = listing?.paged ? (listing.exclude ? (listing.fileCount || 0) - listing.selected.size : listing.selected.size) : 0;
    const empty = listing?.paged ? (listing.empty || !pagedChosen) : listing && !listing.selectAll && listing.selected && !listing.selected.size && !listing.selected.length;
    let label = n >= 2 ? '批量解压' : empty ? '请选择文件' : listing?.selectAll ? '解压全部' : '解压所选';
    if (n >= 2) {
      const sizes = extractSelection().map(p => sourceStats[p]);
      const known = sizes.every(st => st && !st.error);
      label += '(' + n + ' 个包' + (known ? ' · ' + humanSize(sizes.reduce((a, st) => a + (st.size || 0), 0)) : '') + ')';
    } else if (n === 1 && !empty && listing) {
      if (listing.paged) {
        label = (listing.selectAll && !listing.exclude ? '解压全部' : '解压所选') + '(' + pagedChosen + ' 项' + (listing.selectedBytes ? ' · ' + humanSize(listing.selectedBytes) : '') + ')';
      } else {
        const size = selectedExtractBytes();
        const count = listing.selectAll ? ((treeRoot && treeRoot._leafTotal) || listing.count) : listing.selected.size;
        label += '(' + count + ' 项' + (size ? ' · ' + humanSize(size) : '') + ')';
      }
    }
    exBtn.textContent = label;
    const ready = n === 1 && listing?.path === currentExtractPath() && (listing.paged || listing.entries?.length);
    exBtn.disabled = extracting || batchExtracting || (n < 2 && (!ready || !!empty));
  }
  if ($('path-hint')) {
    $('path-hint').textContent = $('path-hint').dataset.source === 'file-manager'
      ? '已从文件管理器打开'
      : '文件路径';
  }
}
async function onExtractPrimary() {
  if (openingArchive || listingBusy) return;
  const paths = extractSelection();
  if (!paths.length) { toast('请先选择要解压的压缩包', 'warning'); return; }
  if (paths.length >= 2 && !extractTyped().length) {
    toast('已在批量模式，请在下方点击「批量解压」开始', 'info');
    return;
  }
  openingArchive = true;
  syncExtractMode();
  try {
    if (cfg?.canRequestAccess) {
      const seq = listGuard.next();
      const ok = await ensureAccess({files:[paths[0]]});
      if (!ok || !listGuard.isCurrent(seq) || currentExtractPath() !== paths[0]) return;
      extractStatKey = '';
      loadExtractStats();
    }
    await doList();
  } finally {
    openingArchive = false;
    syncExtractMode();
  }
}



function looksLikeSplitVolume(path) {
  const name = String(path || '').split('/').pop() || '';
  return /\.(\d{3})$/.test(name) || /\.part\d+\.rar$/i.test(name);
}
function splitNameHint(paths) {
  return paths.filter(looksLikeSplitVolume).map(p => String(p).split('/').pop()).join('、');
}
let batchExtracting = false;
async function onBatchExtract() {
  if (batchExtracting) return;
  const paths = extractSelection();
  if (!paths.length) { toast('请先选择要批量解压的压缩包'); return; }
  
  const splits = paths.filter(looksLikeSplitVolume);
  if (splits.length) {
    showAlert('无法批量解压', '检测到分卷包（' + splitNameHint(paths) + '）。分卷包不支持多选，请单独选择 .001 头文件。');
    return;
  }
  // 缓存密码只对含该绑定的包有效，否则会串到无关包
  const cachedPwd = sessionPassword && (!sessionPasswordPath || paths.includes(sessionPasswordPath)) ? sessionPassword : '';
  const cachedEnc = cachedPwd ? sessionPasswordEncoding : '';
  batchExtracting = true; syncExtractMode();
  try {
    if (paths.length > 200) { toast('单批最多 200 个压缩包', 'warning'); return; }
    const options = onceOptions();
    const dest = $('extract-dest').value.trim();
    if (cfg?.canRequestAccess && !await ensureExtractAccess(paths, dest,
        !options.keepOriginal)) return;
    const prePayload = {
      paths,
      dest: dest || null,
      codepage: $('codepage').value,
      password: cachedPwd || '',
      passwordEncoding: cachedEnc || ''
    };
    let pre = null;
    try {
      pre = {needPassword:false,wrongPassword:[],splitVolumes:[]};
      const cancel = $('precheck-cancel');
      let cancelled = false, failed = false, doneParts = 0;
      const precheckCtrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
      cancel.hidden = false;
      cancel.disabled = false;
      cancel.textContent = '取消预检';
      cancel.removeAttribute?.('title');
      const baseId = Date.now() + '-' + Math.random();
      const dispatchedIds = [];
      const cancelDispatched = () => {
        for (const partId of dispatchedIds) {
          api('/api/cancel-precheck','POST',{id:partId}).catch(() => toast('预检接口未确认取消，将在当前批次结束后停止', 'warning'));
        }
      };
      cancel.onclick = () => {
        if (cancelled || failed) return;
        cancelled = true;
        cancel.disabled = true;
        cancel.textContent = '正在取消…';
        precheckCtrl?.abort();
        cancelDispatched();
      };
      try {
        const parts = [];
        for (let i = 0; i < paths.length; i += 4) parts.push(paths.slice(i, i + 4));
        const results = new Array(parts.length);
        let next = 0;
        // 与服务端单账号同步请求上限 4 对齐，分批并发但合并结果时保持顺序。
        // 每个分片独立 id：服务端按 (uid, id) 去重，共用 id 会让并发分片报 409。
        const worker = async () => {
          while (!cancelled && !failed && next < parts.length) {
            const idx = next++;
            const part = parts[idx];
            const partId = baseId + '-' + idx;
            dispatchedIds.push(partId);
            try {
              results[idx] = await api('/api/batch-precheck', 'POST', {...prePayload, paths: part, id: partId}, 30000, precheckCtrl?.signal || null);
            } catch (err) {
              if (cancelled) return;
              // 单批需要密码不应中断其余批次，汇总后统一询问一次。
              if (err.needPassword) {
                results[idx] = {needPassword:true, wrongPassword:[], splitVolumes:[]};
              } else {
                failed = true;
                precheckCtrl?.abort();
                cancelDispatched();
                throw err;
              }
            }
            doneParts++;
            if (!cancelled && !failed) {
              cancel.textContent = '取消预检 · ' + Math.round(doneParts / parts.length * 100) + '%';
              cancel.title = '已完成 ' + doneParts + ' / ' + parts.length + ' 批';
            }
          }
        };
        await Promise.all(Array.from({ length: Math.min(4, parts.length) }, worker));
        if (cancelled) { toast('已取消预检', 'info'); return; }
        for (const r of results) {
          if (!r) continue;
          pre.needPassword ||= !!r.needPassword;
          pre.wrongPassword.push(...(r.wrongPassword || []));
          pre.splitVolumes.push(...(r.splitVolumes || []));
        }
      } finally {
        cancel.hidden = true;
        cancel.disabled = false;
        cancel.onclick = null;
        cancel.textContent = '取消预检';
        cancel.removeAttribute?.('title');
      }
    } catch (e) {
      if (e.needPassword) { pre = pre || { needPassword:false, wrongPassword:[], splitVolumes:[] }; pre.needPassword = true; }
      else { showAlert('批量解压预检失败', e.message); return; }
    }
    
    const backendSplits = (pre && pre.splitVolumes) || [];
    if (backendSplits.length) {
      showAlert('无法批量解压', '预检发现分卷包（' + backendSplits.length + ' 个）。分卷包不支持多选，请单独选择 .001 头文件。');
      return;
    }
    const wrongList = (pre && pre.wrongPassword) || [];
    const needPwd = !!(pre && pre.needPassword) || wrongList.length > 0;
    let password = cachedPwd || '';
    let encoding = cachedEnc || '';
    // 选择批次复用时先逐包自动尝试，让后台在候选耗尽后统一询问。
    const settings = currentSettings();
    if (needPwd && !(settings.autoPassword && settings.batchPassword)) {
      const wrongNames = wrongList.map(x => String((x && x.path) || x).split('/').pop()).filter(Boolean).slice(0, 5).join('、');
      const desc = wrongList.length
        ? '有 ' + wrongList.length + ' 个压缩包密码错误' + (wrongNames ? '（' + wrongNames + '）' : '') + '，请重新输入解压密码；将用于本批次全部压缩包。'
        : '有压缩包需要解压密码，请输入一次；将用于本批次全部压缩包。';
      
      const ok = await new Promise(resolve => {
        askPassword(desc, (pwd, enc) => { password = pwd || ''; encoding = enc || ''; resolve(true); },
          'extract', () => resolve(false));
      });
      if (!ok) { toast('已取消批量解压'); return; }
      // 密码绑首个包、其余由 batchPayload 显式携带，避免空路径串包
      
      setSessionPassword(password, encoding, paths[0]);
    }
    if (JSON.stringify(paths) !== JSON.stringify(extractSelection()) ||
        dest !== $('extract-dest').value.trim() || options.keepOriginal !== onceOptions().keepOriginal) {
      toast('来源已变化，请重新提交'); return;
    }
    const batchPayload = {
      paths,
      dest: dest || null,
      codepage: $('codepage').value,
      password, passwordEncoding: encoding,
      overwrite: $('policy').value === 'overwrite', autoRename: $('policy').value !== 'skip' && $('policy').value !== 'overwrite', options,
      threads: Number($('ex-threads').value)
    };
    const batchBody = Object.assign({}, batchPayload);
    const trackBatchId = typeof clientRequestIdFor === 'function' && typeof clearClientRequestId === 'function';
    const batchReq = trackBatchId
      ? clientRequestIdFor('/api/batch-extract', batchPayload)
      : {key: '', id: (typeof newClientRequestId === 'function'
          ? newClientRequestId() : 'req_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 12))};
    batchBody.clientRequestId = batchReq.id;
    let res;
    try {
      res = await api('/api/batch-extract', 'POST', batchBody);
    } catch (e) {
      const uncertain = typeof isUncertainSubmitError === 'function'
        ? isUncertainSubmitError(e)
        : (!e || (!e.status && !e.needPassword && (e.networkError === true ||
            /超时|无法连接|断网|Failed to fetch|Load failed|NetworkError/i.test(String(e.message || '')))));
      if (uncertain) {
        toast('批量任务可能已进入队列，请先到任务页确认，避免重复创建', 'warning');
        try { Promise.resolve(refreshTasks()).catch(() => {}); } catch (_) {}
      } else {
        if (trackBatchId) clearClientRequestId(batchReq.key);
        showAlert('批量解压提交失败', e.message);
      }
      return;
    }
    if (trackBatchId) clearClientRequestId(batchReq.key);
    // ids 按提交顺序对应 paths，逐个写入标题以显示对应文件名
    
    const ids = (res && res.ids) || [];
    ids.forEach((id, i) => {
      const name = (paths[i] || '').split('/').pop() || '';
      jobParams.set(id, {
        endpoint: '/api/batch-extract', payload: {path:paths[i]},
        title: '解压 ' + name,
        // 记录确切路径，重试精确取回：同名文件(不同目录)按 basename 会选错包
        
        retryPath: paths[i]
      });
    });
    startMonitor(); // 内部会首次 refreshTasks，勿重复轮询
    const count = (res && res.count) || ids.length;
    toast('任务已提交 ' + count + ' 个' + (batchPayload.autoRename ? '；同名文件将自动重命名' : ''));
    if (count > 0) showTab('tasks');
  } finally {
    batchExtracting = false;
    syncExtractMode();
  }
}
let addingSources = false;
async function addSourcesFromInput() {
  if (addingSources) return;
  const input = $('src-path').value;
  const vals = normalizePathList(input);
  if (!vals.length) { toast('请先输入文件或文件夹路径', 'warning'); return; }
  addingSources = true;
  syncArchiveButton();
  try {
    if (cfg?.canRequestAccess && (!await ensureAccess({sources:vals}) || input !== $('src-path').value)) return;
    sources = mergePaths(sources, vals);
    $('src-path').value = ''; refreshSources();
    clearFieldError($('src-path'));
  } finally {
    addingSources = false;
    syncArchiveButton();
  }
}
$('btn-add-src').onclick = addSourcesFromInput;
$('src-path').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); addSourcesFromInput(); }
});
$('src-path').addEventListener('input', syncArchiveButton);
$('archive-fmt').onchange = () => { syncArchiveFormatOptions(); syncArchiveButton(); };
$('archive-codepage').onchange = () => syncArchiveFormatOptions();
$('volume').onchange = () => {
  applyVolumePreset();
  // 加密 ZIP 不落分卷，直接拒绝以免静默丢弃密码/分卷
  const zip = formatCapabilities($('archive-fmt').value).passwordEncoding;
  if (zip && archivePwd && volumeSelected()) {
    $('volume').value = '0';
    $('volume-size').value = '';
    applyVolumePreset();
    toast('加密 ZIP 不支持分卷；如需分卷请先清除密码或改用 7z', 'warning');
    return;
  }
  syncArchiveFormatOptions();
};

$('volume-size').addEventListener('input', syncArchiveButton);
$('volume-unit').onchange = syncArchiveButton;
let archivePwd = '';
let archivePwdEnc = '';
// 未就绪时同规则兜底：仅7z/zip可加密、仅zip可自定义编码

// 单流单文件格式只能压一个文件，前后端均提前拦截
const SINGLE_STREAM_FORMATS = ['xz', 'bz2', 'gz'];
// 格式基础能力：优先取后端 /api/config 下发的 archiveCapabilities（唯一口径），
// 仅在配置未加载/缺项时回退到 06a-config.js 的同构兜底表。
function formatCapabilities(fmt) {
  const table = (cfg && cfg.archiveCapabilities) || fallbackCapabilities;
  return table[fmt] || { volume: false, archiveCodepage: false, password: false, passwordEncoding: false };
}

function selectedVolumeValue() {
  const v = $('volume').value;
  if (v === 'custom') {
    const n = ($('volume-size').value || '').trim();
    if (!/^[1-9]\d*$/.test(n)) return '';
    return n + $('volume-unit').value;
  }
  return v === '0' ? '' : v;
}
function volumeSelected() { return !!selectedVolumeValue(); }
const MAX_VOLUME_BYTES = 1024 ** 4;
function customVolumeWithinLimit(raw, unit) {
  const factor = { k: 1024, m: 1024 ** 2, g: 1024 ** 3 }[unit] || 1024 ** 2;
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 && n * factor <= MAX_VOLUME_BYTES;
}

function applyVolumePreset() {
  const custom = $('volume').value === 'custom';
  $('volume-custom').hidden = !custom;
  if (custom) $('volume-size').focus();
}
// 结合当前表单状态（文件名编码 / 已设密码）后的实际可用能力，约束与 do_archive 分支对应：
// 传统编码ZIP不支持加密/分卷，加密ZIP不支持分卷。
function capabilities() {
  const fmt = $('archive-fmt') ? $('archive-fmt').value : '7z';
  const base = formatCapabilities(fmt);
  const legacyCp = !!base.archiveCodepage && !!$('archive-codepage').value;
  const zip = base.passwordEncoding;
  return {
    volume: base.volume && !legacyCp && !(zip && !!archivePwd),
    archiveCodepage: base.archiveCodepage,
    password: base.password && !legacyCp,
    passwordEncoding: base.passwordEncoding && !legacyCp
  };
}
// 按格式能力清理表单里不再成立的取值（否则置灰控件仍按旧值提交），返回需要提示的说明与判定依据。
function resetInvalidArchiveOptions(fmtCaps) {
  const notes = [];
  const volume = $('volume'), cp = $('archive-codepage');
  // 不支持分卷时清空输入，避免旧值留到下次切换
  const clearVolume = () => { volume.value = '0'; $('volume-size').value = ''; applyVolumePreset(); };
  if (!fmtCaps.archiveCodepage && cp.value) { cp.value = ''; notes.push('文件名编码已重置为自动'); }
  const legacyCp = !!fmtCaps.archiveCodepage && !!cp.value;
  const zip = fmtCaps.passwordEncoding;
  if (!fmtCaps.volume && volumeSelected()) {
    clearVolume(); notes.push('该格式不支持分卷，已改为不分卷');
  }
  if (legacyCp) {
    if (archivePwd) {
      archivePwd = ''; archivePwdEnc = ''; syncArchivePwdButton();
      notes.push('非 UTF-8 文件名的 ZIP 不支持加密，已清除密码');
    }
    if (volumeSelected()) { clearVolume(); notes.push('非 UTF-8 文件名的 ZIP 不支持分卷，已改为不分卷'); }
  } else if (zip && archivePwd && volumeSelected()) {
    clearVolume(); notes.push('加密 ZIP 不支持分卷，已改为不分卷');
  }
  if (!fmtCaps.password && archivePwd) {
    archivePwd = ''; archivePwdEnc = ''; syncArchivePwdButton();
    notes.push('当前格式不支持加密，已清除密码');
  }
  if (!fmtCaps.passwordEncoding) archivePwdEnc = '';
  return { notes, legacyCp, zip };
}

// 分卷/密码按钮的置灰原因文案：按「格式本身不支持 → 传统编码 → 加密 ZIP」的优先序给出。
function archiveOptionTitles(fmt, fmtCaps, legacyCp, zip) {
  const volTitle = !fmtCaps.volume
    ? (fmt === 'tar' ? 'tar 格式本身无法分卷' : '该格式不支持分卷，请改用 7z 或 zip')
    : legacyCp ? '非 UTF-8 文件名的 ZIP 不支持分卷'
    : (zip && archivePwd) ? '加密 ZIP 不支持分卷，如需分卷请先清除密码或改用 7z' : '';
  const pwdTitle = !fmtCaps.password
    ? '当前格式不支持加密，请改用 7z 或 zip'
    : legacyCp ? '非 UTF-8 文件名的 ZIP 由内置写入器生成，不支持加密'
    : '设置压缩密码或选择密码库中的密码';
  return { volTitle, pwdTitle };
}

// 把 caps 与置灰文案落到各控件上。
function applyArchiveOptionWidgets(caps, titles) {
  const volume = $('volume'), cp = $('archive-codepage'), pwdBtn = $('btn-archive-pwd');
  const { volTitle, pwdTitle } = titles;
  setMuted(volume, !caps.volume, volTitle);
  $('volume-size').disabled = !caps.volume;
  $('volume-unit').disabled = !caps.volume;
  setMuted(cp, !caps.archiveCodepage, caps.archiveCodepage ? '' : '非 UTF-8 文件名编码仅支持 ZIP');
  // 按钮自置灰；其余在父级，语义不同不套 setMuted
  pwdBtn.disabled = !caps.password;
  pwdBtn.classList.toggle('is-muted', !caps.password);
  pwdBtn.title = pwdTitle;
  // 密码编码控件由 askPassword 初始化，这里不改写以免压缩/解压页共用串状态

  const tip = $('file-fmt-tip');
  if (tip) { tip.textContent = volTitle; tip.hidden = caps.volume; }
  const wrap = $('src-chips');
  if (wrap) for (const chip of wrap.querySelectorAll('.chip')) {
    chip.classList.toggle('cant-volume', !caps.volume);
    chip.title = caps.volume ? (chip.dataset.path || '') : volTitle;
  }
}

function syncArchiveFormatOptions(opts) {
  // 自动重置已由置灰表达，不再重复弹 toast
  const quiet = !!(opts && opts.quiet);
  const fmt = $('archive-fmt') ? $('archive-fmt').value : '7z';
  const fmtCaps = formatCapabilities(fmt);
  const { notes, legacyCp, zip } = resetInvalidArchiveOptions(fmtCaps);
  const caps = capabilities();
  applyArchiveOptionWidgets(caps, archiveOptionTitles(fmt, fmtCaps, legacyCp, zip));
  if (notes.length && !quiet) toast(notes.join('；'), 'warning');
  return caps;
}
function syncArchivePwdButton() {
  const btn = $('btn-archive-pwd');
  btn.textContent = archivePwd ? '已设置（点此修改）' : '设置密码…';
  btn.classList.toggle('is-set', !!archivePwd);
}
$('btn-archive-pwd').onclick = () => {
  
  askPassword('设置压缩密码；留空则不加密。', (pwd, encoding) => {
    const had = !!archivePwd;
    archivePwd = pwd || '';
    // 空密码即不加密，编码一并清掉；非 zip 固定 UTF-8，避免保留误选
    archivePwdEnc = (archivePwd && capabilities().passwordEncoding) ? (encoding || '') : '';
    syncArchivePwdButton();
    // 先给本次操作的反馈；随后回算分卷若另有提示，会覆盖成更紧急的那条
    if (archivePwd) toast('压缩密码已设置');
    else if (had) toast('已清除压缩密码');
    // 设密码可能使分卷失效，立刻回算
    syncArchiveFormatOptions();
    packSummary();
  }, 'archive');
};
$('btn-archive').onclick = async () => {
  // 慢网双击会起两个任务写同一输出文件，故防重。
  // 必须同步置位：校验阶段有多个 await，晚置位会让这些窗口内可并发进入。
  if (archiving) return;
  archiving = true;
  $('btn-archive').disabled = true;
  try {
    const out = $('archive-out').value.trim();
    const typed = normalizePathList($('src-path').value);
    const allSources = mergePaths(sources, typed);
    if (!allSources.length) {
      setFieldError($('src-path'), '请输入源文件或文件夹路径，或点击上方“选文件 / 选文件夹”添加');
      $('src-path').focus();
      toast('请先添加要压缩的文件或文件夹', 'warning');
      return;
    }
    if (cfg?.canRequestAccess) {
      const first = allSources[0];
      const destination = out || parentPath(first) + '/';
      const ok = await ensureAccess({sources:allSources, output:destination});
      if (!ok) return;
      if (out !== $('archive-out').value.trim() ||
          JSON.stringify(allSources) !== JSON.stringify(mergePaths(sources,normalizePathList($('src-path').value)))) {
        toast('压缩路径已变化，请重新提交'); return;
      }
    }
    // xz/bz2/gz 遇目录/多源会报退出码2，提前拦截并给建议
  
    const curFmt = $('archive-fmt').value;
    if (SINGLE_STREAM_FORMATS.includes(curFmt)) {
      // 手输路径可能还没统计过：先补齐大小/类型，再判断目录与多源
      const unknown = allSources.filter(s => !sourceStats[s]);
      if (unknown.length) {
        try {
          const items = await statPaths(unknown);
          cacheSourceStats(items, unknown);
        } catch (e) {  }
      }
      const anyDir = allSources.some(s => sourceStats[s] && sourceStats[s].dir);
      if (allSources.length > 1 || anyDir) {
        toast(curFmt + ' 只能压缩单个文件，目录或多个文件请改用 tar.' + curFmt, 'warning');
        return;
      }
    }
    // 置灰项不再提交，避免后端按无效组合报错
    const caps = capabilities();
    const volume = caps.volume ? selectedVolumeValue() : '';
  
    const volRaw = ($('volume').value === 'custom') ? ($('volume-size').value || '').trim() : '';
    if (caps.volume && $('volume').value === 'custom' && !/^[1-9]\d*$/.test(volRaw)) {
      setFieldError($('volume-size'), '请输入正整数分卷大小，例如 50、1024');
      $('volume-size').focus();
      toast('请填写有效的分卷大小（正整数，单位 KB/MB/GB）', 'warning'); return;
    }
    if (caps.volume && $('volume').value === 'custom' &&
        !customVolumeWithinLimit(volRaw, $('volume-unit').value)) {
      setFieldError($('volume-size'), '分卷大小超出允许上限（最大 1024 GB）');
      $('volume-size').focus();
      toast('分卷大小超出允许上限', 'warning'); return;
    }
    // 校验通过才清空并入来源，失败保留输入避免重填
    sources = allSources; $('src-path').value = ''; refreshSources();
    const output = out || defaultOut();
    await startJob('/api/archive', {
      sources: allSources, output, fmt: $('archive-fmt').value,
      level: Number($('level').value), threads: Number($('ar-threads').value),
      volume: volume,
      password: caps.password ? (archivePwd || null) : null,
      passwordEncoding: caps.passwordEncoding ? (archivePwdEnc || '') : '',
      archiveCodepage: caps.archiveCodepage ? $('archive-codepage').value : '',
      overwrite: $('ar-policy').value === 'overwrite',
      autoRename: $('ar-policy').value === 'rename'
    }, '压缩 ' + allSources.length + ' 项');
  } finally {
    archiving = false;
    syncArchiveButton();   // 期间来源可能被删光，按当前状态重算启用
  }
};
let clearingTasks = false;
$('btn-clear-tasks').onclick = async () => {
  if (clearingTasks) return;
  clearingTasks = true;
  $('btn-clear-tasks').disabled = true;
  try {
    const {ids} = await api('/api/jobs/clear', 'POST', {preview:true});
    if (!ids?.length) { toast('没有可清除的已结束任务', 'info'); return; }
    if (!(await confirmDialog('清除 ' + ids.length + ' 条已结束任务记录？待处理任务和磁盘文件将保留。',
      { title: '清除已结束任务', action: '清除', danger: true }))) return;
    const r = await api('/api/jobs/clear','POST',{ids});
    refreshTasks(); toast('已清除 ' + r.ids.length + ' 条记录', 'success');
  }
  catch (e) { toast('清除失败: ' + e.message, 'error'); }
  finally { clearingTasks = false; $('btn-clear-tasks').disabled = false; }
};
if ($('parallel-limit').dataset && !$('parallel-limit').dataset.confirmedValue)
  $('parallel-limit').dataset.confirmedValue = $('parallel-limit').value;
let parallelSaving = false;
$('parallel-limit').onchange = async () => {
  const sel = $('parallel-limit');
  const oldValue = sel.dataset.confirmedValue || sel.value;
  const nextValue = sel.value;
  if (parallelSaving) { sel.value = oldValue; toast('并行任务数正在保存，请稍候', 'info'); return; }
  parallelSaving = true;
  sel.disabled = true;
  sel.title = '正在保存全局并行任务数…';
  try {
    const n = Number(nextValue);
    await api('/api/parallel', 'POST', { action: 'set', max: n });
    sel.dataset.confirmedValue = nextValue;
    toast('并行任务数已设为 ' + n, 'success');
  } catch (e) {
    sel.value = oldValue;
    toast('设置失败: ' + e.message, 'error');
  } finally {
    parallelSaving = false;
    sel.disabled = cfg?.canSetParallel === false;
    sel.title = sel.disabled ? '只有飞牛管理员可以修改全局并发' : '';
    refreshTasks();
  }
};


function pageSelection() {
  if (listing.selectAll) return {listingId:listing.listingId};
  return {selection:{id:listing.listingId,ids:[...listing.selected],exclude:listing.exclude}};
}

// —— 职责：fnOS 文件选择器与内置浏览器 ——
const PICK_CANCELLED = 'cancelled';
const PICK_FAILED = 'failed';
function pickerCancelled(error) {
  if (error == null || error === false || error === '') return true;
  if (error === -1 || error?.code === -1 || error?.code === '-1') return true;
  // fnOS 选择器点取消/关闭时返回通用失败对象 {code:1,msg:"Operation failed",data:[]}。
  // 仅在 data 为空数组且消息为空/通用时视为取消；有具体原因或路径时仍按失败提示。
  if (typeof error === 'object' && error.code != null && String(error.code) !== '0' &&
      Array.isArray(error.data) && error.data.length === 0 &&
      /^(operation failed|failed|error)?$/i.test(String(error.msg ?? error.message ?? '').trim())) return true;
  return [error, error?.name, error?.code, error?.message, error?.msg, error?.status, error?.reason]
    .some(v => typeof v === 'string' && /cancel|abort|dismiss|用户关闭|取消|关闭选择器/i.test(v));
}
function authorizationCancelled(error) {
  return !!(error?.authDenied ||
    [error?.msg, error?.message, error?.reason].some(v => typeof v === 'string' &&
      /拒绝|\bdenied\b|未授权|未获得授权|无权限|未同意|取消授权/i.test(v)));
}
async function pickInto(target, directory, multiple) {
  if (app.isStandaloneWeb) return PICK_FAILED;
  if (grantBusy) { toast('正在处理目录授权，请稍后重试'); return PICK_CANCELLED; }
  let picked;
  let legacy = !cfg?.canRequestAccess || typeof app.pickUserFile !== 'function';
  if (!legacy) {
    try {
      const res = await app.pickUserFile({multiple:!!multiple && !directory, directory:!!directory,
        title:directory ? '选择文件夹' : '选择文件', okText:'选择并授权'});
      picked = Array.isArray(res) ? res.map(grantPath) : grantResult(res);
    } catch (e) {
      if (pickerCancelled(e)) {
        if (authorizationCancelled(e)) toast(authorizationFailure(e).message);
        return PICK_CANCELLED;
      }
      if (!grantUnavailable(e)) {
        toast(authorizationCancelled(e) ? authorizationFailure(e).message :
          e.msg || e.message || '飞牛未授予访问权限');
        return PICK_CANCELLED;
      }
      legacy = true;
    }
  }
  if (legacy) {
    try {
      picked = await app.pickFile({ multiple: !!multiple, directory: !!directory });
    } catch (e) {
      if (pickerCancelled(e)) {
        if (authorizationCancelled(e)) toast(authorizationFailure(e).message);
        return PICK_CANCELLED;
      }
      toast('飞牛选择器不可用，已切换至内置浏览器');
      return PICK_FAILED;
    }
  }
  if (!Array.isArray(picked) || !picked.length) return PICK_CANCELLED;
  if (directory && (target.id === 'download-source' || target.id === 'download-dest')) {
    return await pickDownloadDirectory(target, picked[0]) ? picked[0] : PICK_CANCELLED;
  }
  const request = directory ? {dirs:picked} : {files:picked};
  if (!await ensureAccess({...request, picked:!legacy, legacy})) return PICK_CANCELLED;
  {
    if (target === $('open-path')) {
      // 选中的包进 chip（显示文件名），输入框不堆路径；已选的继续保留
      addExtractPicked(picked);
      target.value = '';
      invalidateListing();
    } else if (target.id === 'src-path') {
      sources = mergePaths(sources, picked);
      target.value = '';
      refreshSources();
    } else {
      target.value = picked[0];
      target.dispatchEvent(new Event('input',{bubbles:true}));
    }
  }
  return picked[0];
}

let browseTarget = null;
let browsePath = '';
let browseMulti = false;
let browseDirOnly = false;
let browseSelection = new Set();
const browseRecent = [];
function renderPickedPaths() {
  const box = $('browse-picked');
  box.replaceChildren();
  box.hidden = !browseSelection.size;
  for (const path of browseSelection) {
    const remove = document.createElement('button');
    remove.type = 'button'; remove.className = 'ghost';
    remove.title = path; remove.textContent = path + ' ×';
    remove.setAttribute('aria-label', '取消选中 ' + path);
    remove.onclick = () => { browseSelection.delete(path); refreshBrowseRows(); };
    box.appendChild(remove);
  }
}
function refreshBrowseRows() {
  renderPickedPaths();
  // 只更新勾选态，避免丢滚动位
  for (const b of document.querySelectorAll('#browse-list .browse-item')) {
    const path = b.dataset.browsePath;
    if (!path) continue;
    const on = browseSelection.has(path);
    if (on === b.classList.contains('selected')) continue;
    b.classList.toggle('selected', on);
    if (b.classList.contains('browse-file')) b.setAttribute('aria-pressed', String(on));
    const mark = b.querySelector('.browse-check');
    if (mark) {
      mark.textContent = on ? '已选' : '未选';
      if (mark.getAttribute('role') === 'checkbox') mark.setAttribute('aria-checked', on ? 'true' : 'false');
    }
  }
}
function renderBrowseRoots() {
  const box = $('browse-quick');
  const list = $('browse-quick-list');
  if (!box || !list) return;
  const roots = [...grantRoots.map(path => ({ path, label:'授权 · ' + path.split('/').pop() })),
    ...(cfg?.browseRoots || []), ...browseRecent.map(path => ({path,label:'最近 · ' + path.split('/').pop()}))];
  const seen = new Set();
  list.innerHTML = '';
  if (!roots.length) { box.hidden = true; return; }
  box.hidden = false;
  for (const root of roots) {
    if (seen.has(root.path)) continue;
    seen.add(root.path);
    const b = document.createElement('button');
    b.className = 'browse-root'; b.type = 'button';
    b.textContent = root.label || root.path;
    b.title = root.path;
    
    b.onclick = () => renderBrowser(root.path);
    list.appendChild(b);
  }
}
async function openBrowser(target, startPath, multi, isDir) {
  browseTarget = target;
  browseMulti = !!multi;
  browseDirOnly = !!isDir;
  browseSelection = new Set(
    browseMulti && !browseDirOnly ? normalizePathList(target.value) : []
  );
  $('browse-hint').hidden = !browseMulti || browseDirOnly;
  $('browse-current-folder').hidden = !browseMulti;
  $('browse-ok').textContent = browseMulti ? '添加所选' : '选择此路径';
  $('browse-ok').disabled = false;
  browseModalSeq++;
  // 起点取首段路径的父目录，别整串按 / 切
  const first = target.value.split(/\r?\n|,\s*(?=\/vol\d+\/)/)[0].trim();
  browsePath = (startPath || (first ? first.split('/').slice(0, -1).join('/') : '') || (cfg && cfg.home) || '');
  renderPickedPaths();
  renderBrowseRoots();
  openModal('browse-modal', '#browse-modal .modal-box');
  // 快捷根目录只在内置浏览器中使用。慢速 ACL 查询不阻塞首屏或当前目录。
  if (cfg?.deferBrowseRoots) {
    cfg.browseRoots = [];
    const selection = browseSelection;
    api('/api/browse-roots').then(result => {
      if (selection !== browseSelection || !browseTarget) return;
      cfg.browseRoots = result.browseRoots;
      renderBrowseRoots();
    }).catch(() => { /* 快捷入口不可用时仍可直接浏览有权访问的目录 */ });
  }
  if (cfg?.canRequestAccess) {
    const seq = browseGuard.next();
    await loadAuthorizations();
    if (!browseGuard.isCurrent(seq) || browseTarget !== target) return;
    renderBrowseRoots();
    if (grantRoots.length && !grantRoots.some(root => coversDirectory(root, browsePath))) {
      browsePath = grantRoots[0];
    }
  }
  await renderBrowser(browsePath);
}
let searchTimer, browseModalSeq = 0;
async function renderBrowser(path, offset=0, query='') {
  $('browse-list').setAttribute('aria-busy', 'true');
  if (offset > 0) {
    const liveQuery = ($('browse-search').value || '').trim();
    // 防抖未落定时先按实时关键词查首屏，避免旧 offset 与旧关键词混用
    if (searchTimer) {
      clearTimeout(searchTimer);
      searchTimer = null;
      const currentPath = $('browse-path').value.trim() || browsePath || path;
      return renderBrowser(currentPath, 0, liveQuery);
    }
    query = liveQuery;
  } else {
    clearTimeout(searchTimer);
    searchTimer = null;
  }
  const seq = browseGuard.next();
  if (!offset) {
    const loading = document.createElement('p');
    loading.className = 'empty browse-loading';
    loading.textContent = '正在加载目录…';
    $('browse-list').replaceChildren(loading);
  }
  try {
    const r = await api('/api/browse', 'POST', { path: path || '', offset, limit: 120, query, dirsOnly:browseDirOnly });
    if (!browseGuard.isCurrent(seq)) return;  // 丢弃乱序回包，只渲染最后一次点击的目录
    browsePath = r.path;
    if (r.path && !browseRecent.includes(r.path)) {
      browseRecent.unshift(r.path);
      browseRecent.length = Math.min(5, browseRecent.length);
    }
    $('browse-path').value = r.path;
    // 分页时不回写搜索框，避免打断正在输入的内容
    $('btn-browse-current-folder').textContent =
      '选择当前文件夹：' + (r.path.split('/').pop() || r.path);
    if (!offset) $('browse-search').value = query;
    const crumb = $('browse-crumb');
    crumb.replaceChildren();
    let prefix = '';
    for (const part of r.path.split('/').filter(Boolean)) {
      const segment = document.createElement('button');
      prefix += '/' + part;
      const dest = prefix;
      segment.textContent = part; segment.className = 'ghost';
      segment.onclick = () => renderBrowser(dest);
      crumb.append(' / ', segment);
    }
    const list = $('browse-list');
    if (!offset) list.innerHTML = '';
    list.querySelector('.browse-next')?.remove();
    // 卷根之上不可浏览，省略「上级目录」以免请求越界
    const parent = parentPath(r.path);
    if (parent && !offset) {
      const up = document.createElement('button');
      up.className = 'browse-item browse-up'; up.type = 'button';
      up.textContent = '↑ 上级目录';
      up.onclick = () => renderBrowser(parent);
      list.appendChild(up);
    }
    if (!r.next && !r.entries.length && !list.querySelector("[data-browse-name]")) {
      const empty = document.createElement('p'); empty.className = 'muted empty';
      empty.textContent = '此目录下没有可访问的文件或文件夹'; list.appendChild(empty);
    }
    for (const e of r.entries) {
      if (!e.dir && browseDirOnly) continue;
      const multiFolder = e.dir && browseMulti;
      const b = document.createElement(multiFolder ? 'div' : 'button');
      b.className = 'browse-item';
      if (!multiFolder) b.type = 'button';
      b.dataset.browsePath = e.path;
      b.dataset.browseName = e.name;
      if (e.dir) {
        const chosen = browseMulti && browseSelection.has(e.path);
        b.classList.add('browse-folder');
        if (chosen) b.classList.add('selected');
        if (multiFolder) {
          // 外层容器与进入、勾选两个按钮平级，避免 button 内嵌套可交互控件
          const toggle = () => {
            if (browseSelection.has(e.path)) browseSelection.delete(e.path);
            else browseSelection.add(e.path);
            refreshBrowseRows();
          };
          const mark = document.createElement('button');
          mark.type = 'button';
          mark.className = 'browse-check';
          mark.textContent = chosen ? '已选' : '未选';
          mark.setAttribute('role', 'checkbox');
          mark.setAttribute('aria-checked', chosen ? 'true' : 'false');
          mark.setAttribute('aria-label', '选择 ' + e.name);
          mark.onclick = (ev) => { ev.stopPropagation(); toggle(); };
          const openDir = document.createElement('button');
          openDir.type = 'button';
          openDir.className = 'browse-open';
          openDir.textContent = e.name;
          openDir.onclick = (ev) => { ev.stopPropagation(); renderBrowser(e.path, 0, ''); };
          b.onclick = toggle;
          b.appendChild(mark);
          b.appendChild(openDir);
        } else {
          b.textContent = e.name;
          // 单选进目录时清此前文件选择，避免确定时取到旧文件
          b.onclick = () => { browseSelection.clear(); renderBrowser(e.path); };
        }
      } else {
        const chosen = browseSelection.has(e.path);
        b.classList.add('browse-file');
        if (chosen) b.classList.add('selected');
        b.setAttribute('aria-pressed', String(chosen));
        const mark = document.createElement('span');
        mark.className = 'browse-check';
        mark.setAttribute('aria-hidden', 'true');
        mark.textContent = chosen ? '已选' : '未选';
        const label = document.createElement('span');
        label.className = 'browse-file-name';
        label.textContent = e.name;
        b.append(mark, label);
        b.onclick = () => {
          if (browseMulti) {
            if (browseSelection.has(e.path)) browseSelection.delete(e.path);
            else browseSelection.add(e.path);
            refreshBrowseRows();
          } else {
            
            browseSelection.clear(); browseSelection.add(e.path);
            $('browse-path').value = e.path;
            refreshBrowseRows();
          }
        };
      }
      list.appendChild(b);
    }
    if (r.next) {
      const more = document.createElement('button');
      more.className = 'ghost browse-next';
      more.textContent = '加载更多';
      more.onclick = () => {
        more.disabled = true;
        more.textContent = '加载中…';
        renderBrowser(r.path, r.next, ($('browse-search').value || '').trim());
      };
      list.appendChild(more);
    }
  } catch (err) {
    if (!browseGuard.isCurrent(seq)) return;
    const list = $('browse-list');
    if (!offset) {
      list.innerHTML = '';
      const p = document.createElement('p'); p.className = 'empty'; p.textContent = '无法打开目录：' + err.message;
      list.appendChild(p);
    } else {
      // 分页失败保留已加载行与勾选态，仅恢复“加载更多”供重试
      const more = list.querySelector('.browse-next');
      if (more) { more.disabled = false; more.textContent = '重试加载'; }
      toast('加载目录失败: ' + (err.message || '请重试'), 'error');
    }
  } finally {
    if (browseGuard.isCurrent(seq)) $('browse-list').setAttribute('aria-busy', 'false');
  }
}
$('btn-browse-current-folder').onclick = () => {
  
  if (!browseTarget || !browseMulti || !browsePath) return;
  if (browseSelection.has(browsePath)) browseSelection.delete(browsePath);
  else browseSelection.add(browsePath);
  refreshBrowseRows();
};
function closeBrowseModal() {
  browseModalSeq++;
  clearTimeout(searchTimer);
  browseGuard.invalidate();
  closeModal('browse-modal'); browseTarget = null; browseDirOnly = false; browseSelection.clear();
}
let browseSubmitting = false;
$('browse-cancel').onclick = closeBrowseModal;
$('browse-ok').onclick = async () => {
  if (!browseTarget || browseSubmitting) return;
  const targetEl = browseTarget, seq = browseModalSeq;
  const typed = $('browse-path').value.trim();
  const label = browseMulti ? '添加所选' : '选择此路径';
  browseSubmitting = true;
  $('browse-ok').disabled = true;
  $('browse-ok').textContent = '正在确认…';
  try {
    if (browseDirOnly && ['download-source','download-dest'].includes(targetEl.id)) {
      const path = typed || browsePath;
      closeBrowseModal();
      await pickDownloadDirectory(targetEl, path);
      return;
    }
    if (browseMulti) {
      if (typed && typed !== browsePath) {
        for (const p of normalizePathList(typed)) browseSelection.add(p);
        refreshBrowseRows();
      }
      const picked = [...browseSelection];
      if (!picked.length) { toast('请先勾选或输入要添加的路径', 'info'); return; }
      // 内置浏览器写回路径不走原生选择器，须在此补齐授权；失败时保留选择器和已选项。
      if (cfg?.canRequestAccess && !await ensureAccess(
          targetEl === $('src-path') ? {sources: picked} : {files: picked})) {
        toast('未取得所选路径的访问权限，选择器已保持打开，可调整后重试', 'warning');
        return;
      }
      if (browseTarget !== targetEl || seq !== browseModalSeq) return;
      if (targetEl === $('src-path')) {
        sources = mergePaths(sources, picked);
        targetEl.value = '';
        refreshSources();
      } else if (targetEl === $('open-path')) {
        // 与压缩页一致：选中的包进 chip（显示文件名），输入框不堆路径
        addExtractPicked(picked);
        targetEl.value = '';
        invalidateListing();
      } else {
        const existing = targetEl.value.split(/\r?\n|,\s*(?=\/vol\d+\/)/).map(s => s.trim()).filter(Boolean);
        targetEl.value = [...new Set([...existing, ...picked])].join(', ');
        targetEl.dispatchEvent(new Event('input', {bubbles:true}));
      }
    } else {
      // 选中项优先于路径栏（路径栏仅手输兜底）
      const chosen = !browseDirOnly && browseSelection.size === 1 ? [...browseSelection][0] : null;
      const value = chosen || typed || browsePath;
      if (!value) { toast('请先选择或输入路径', 'info'); return; }
      targetEl.value = value;
      targetEl.dispatchEvent(new Event('input', {bubbles:true}));
      if (targetEl === $('open-path')) invalidateListing();
    }
    closeBrowseModal();
  } catch (e) {
    toast('路径确认失败: ' + e.message, 'error');
  } finally {
    browseSubmitting = false;
    if (seq === browseModalSeq) {
      $('browse-ok').disabled = false;
      $('browse-ok').textContent = label;
    }
  }
};
$('browse-path').onkeydown = (e) => {
  if (e.key === 'Enter' && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    const next = $('browse-path').value.trim();
    if (next) {
      browseSelection.clear();
      refreshBrowseRows();
      renderBrowser(next, 0, '');
    }
  }
};

for (const [btnId, target, isDir, multi] of [
  ['btn-pick', $('open-path'), false, true],
  ['btn-pick-src', $('src-path'), false, true],
  ['btn-pick-src-dir', $('src-path'), true, true],
  ['btn-pick-dest', $('extract-dest'), true, false],
  ['download-pick-source', $('download-source'), true, false],
  ['download-pick-dest', $('download-dest'), true, false],
  ['btn-pick-out', $('archive-out'), true, false],
]) {
  const btn = $(btnId);
  if (!btn) continue;
  if (typeof app.pickUserFile === 'function' || typeof app.pickFile === 'function') {
    btn.onclick = async () => {
      if (btn.disabled) return;
      btn.disabled = true;
      try {
        if (await pickInto(target, isDir, multi) === PICK_FAILED) await openBrowser(target, '', multi, isDir);
      } finally { btn.disabled = false; }
    };
  } else {
    btn.onclick = () => openBrowser(target, '', multi, isDir);
  }
}

$('browse-search').oninput = () => {
  const query = $('browse-search').value.trim();
  browseGuard.invalidate();
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    searchTimer = null;
    renderBrowser(browsePath,0,query);
  },220);
};

// —— 职责：解压任务选项、目标预览、压缩摘要与常用设置 ——
function updateDestination() {
  const batch = extractSelection().length > 1;
  $('source-toggle').hidden = !listing || batch;
  if (!listing || batch) $('panel-extract').classList.remove('compact-source');
  $('source-toggle').textContent = $('panel-extract').classList.contains('compact-source') ? '更换或添加' : '收起';
  const src = currentExtractPath();
  const home = $('extract-dest').value.trim() || parentPath(src);
  const root = treeRoot?.children.size === 1 ? treeRoot.children.values().next().value : null;
  const name = listing?.outputRoot || (root?.folder ? root.name : src.split('/').pop().replace(/(\.tar)?\.[^.]+$/i, ''));
  $('target-preview').textContent = !src && !batch ? '' : batch ? '预计输出：分别按包名或顶层文件夹输出到 ' + (home || '各压缩包所在目录') :
    '预计输出：' + (listing?.outputRoot || name ? (home.replace(/\/$/, '') + '/' + (listing?.outputRoot || name)) : home);
  $('overwrite-warning').hidden = $('policy').value !== 'overwrite';
  $('delete-warning').hidden = $('once-keep').checked;
  $('once-nested').hidden = !$('once-recursive').checked;
  $('once-nested').querySelector('summary').textContent = '嵌套选项 · ' +
    ($('once-clean').checked ? '删除中间包' : '保留中间包') +
    ($('once-protect-resources').checked ? ' · 跳过资源目录' : '') +
    ($('once-pair-volumes').checked ? ' · 配对分卷' : '') +
    ($('once-hidden').checked ? ' · 识别隐藏包' : '');
  $('once-carriers').parentElement.hidden = !$('once-hidden').checked;
  $('once-carriers').disabled = !$('once-hidden').checked || !$('once-clean').checked;
}
const onceEdited = new Set();
for (const id of ['once-recursive','once-clean','once-protect-resources','once-pair-volumes',
  'once-hidden','once-carriers','once-keep']) {
  $(id).addEventListener('change', () => onceEdited.add(id));
}
function resetOnceOptions(preserve = false) {
  if (!preserve) onceEdited.clear();
  const s = currentSettings();
  $('once-recursive').dataset.ready = 'yes';
  if (!onceEdited.has('once-recursive')) $('once-recursive').checked = s.recursiveExtract;
  if (!onceEdited.has('once-clean')) $('once-clean').checked = s.cleanupNested;
  if (!onceEdited.has('once-protect-resources')) $('once-protect-resources').checked = s.protectResources;
  if (!onceEdited.has('once-pair-volumes')) $('once-pair-volumes').checked = s.pairVolumes;
  if (!onceEdited.has('once-hidden')) $('once-hidden').checked = s.detectHiddenArchives;
  if (!onceEdited.has('once-carriers')) $('once-carriers').checked = s.keepHiddenCarriers;
  if (!onceEdited.has('once-keep')) $('once-keep').checked = !s.deleteOriginal;
  $('once-keep').disabled = false;
  $('once-keep').title = '';
  $('limit-summary').textContent = '最多 ' + s.recursiveDepth + ' 层 · ' + s.recursiveLimit + ' 个内层包 · ' +
    (s.nestedBudgetMiB ? s.nestedBudgetMiB + ' MiB' : '无额外体积上限');
  updateDestination();
}
$('source-toggle').onclick = () => {
  $('panel-extract').classList.toggle('compact-source');
  updateDestination();
};
$('panel-extract').addEventListener('input',updateDestination);
$('panel-extract').addEventListener('change',updateDestination);
$('check-archive').onclick = async () => {
  if (!listing || extractSelection().length !== 1) return;
  const path = listing.path;
  $('check-archive').disabled = true;
  try {
    await startJob('/api/test', {path,...cachedPasswordFor(path)},'检测 ' + path.split('/').pop());
  } finally { $('check-archive').disabled = false; }
};
function packSummary() {
  const typed = $('src-path').value.trim();
  const size = sources.reduce((s,p) => s + (sourceStats[p]?.size || 0),0);
  const known = !typed && sources.every(p => sourceStats[p] && !sourceStats[p].error);
  const dest = $('archive-out').value.trim() || defaultOut();
  const encrypted = archivePwd && capabilities().password;
  const overwriteWarning = $('ar-overwrite-warning');
  if (overwriteWarning) overwriteWarning.hidden = $('ar-policy').value !== 'overwrite';
  const hasSources = !!(sources.length || typed);
  $('pack-summary').textContent = (hasSources ? (known ? humanSize(size) : '大小未知') +
    ' · ' + dest + (selectedVolumeValue() ? '.001 …' : '') : '请先选择文件或文件夹') +
    (encrypted ? ($('archive-fmt').value === '7z' ? ' · 加密并隐藏文件名' : ' · 加密内容') : ' · 未加密');
}
$('panel-create').addEventListener('input',packSummary);
$('panel-create').addEventListener('change',packSummary);

function loadDefaults() {
  const s = currentSettings();
  for (const [key, id, label] of [['defaultFormat','archive-fmt','压缩格式'],['defaultLevel','level','压缩级别'],
    ['defaultPolicy','policy','同名处理'],['defaultThreads','ex-threads','线程数']]) {
    const el = $(id);
    if (s[key]) el.value = s[key];
    el.onchange = () => {
      if (key === 'defaultFormat') { syncArchiveFormatOptions(); syncArchiveButton(); }
      const value = el.value;
      settingsSaveChain = settingsSaveChain.then(async () => {
        try {
          const r = await api('/api/settings','POST',{[key]:value});
          if (r.settings?.[key] !== value) throw Error('服务器未保存偏好设置');
          cfg.settings = r.settings;
          saveRetry(key);
        } catch (e) {
          if (el.value === value) saveRetry(key,label,() => { el.value = value; el.dispatchEvent(new Event('change')); });
          toast('保存失败 ' + e.message, 'error');
        }
      });
    };
  }
  $('ar-threads').value = $('ex-threads').value;
  syncArchiveFormatOptions({quiet:true});
  packSummary();
}
// 折叠摘要与保存状态分开，避免后台返回时覆盖摘要或展开后恢复旧状态。
const foldControls = [];
// 现有各栏的折叠位已持久化，新增栏使用下一个位，不随显示顺序变化。
const settingCards = [document.querySelector('#panel-settings .card:has(#vault-list)'),
  ...document.querySelectorAll('#panel-settings .card:not(.authorizations):not(:has(#vault-list))'),
  document.querySelector('#panel-settings .authorizations')];
function updateFoldSummaries() {
  const s = currentSettings();
  for (const card of settingCards) {
    if (!card.classList.contains('folded')) continue;
    const summary = card.querySelector('.fold-summary');
    if (card.querySelector('#vault-list')) {
      summary.textContent = vaultLoaded ? vault.length + ' 条记录' : '当前账号的密码';
    } else if (card.classList.contains('authorizations')) {
      summary.textContent = $('grant-count').textContent;
    } else if (card.querySelector('#set-recursive')) {
      summary.textContent = (s.recursiveExtract ? s.recursiveDepth + ' 层 · ' + s.recursiveLimit +
        ' 个包' + (s.cleanupNested ? ' · 清理中间包' : '') : '未开启内层解压') +
        (s.deleteOriginal ? ' · 全部成功后删除原包' : ' · 保留原包');
    } else {
      summary.textContent = (s.autoPassword ? '自动尝试开启' : '自动尝试关闭') +
        (s.autoStartFromOpen ? ' · 自动解压开启' : ' · 自动解压关闭');
    }
  }
}
for (const card of settingCards) {
  const head = card.querySelector('.card-head');
  const summary = document.createElement('small');
  summary.className = 'fold-summary';
  const toggle = document.createElement('button');
  const title = head.querySelector('h2').textContent;
  toggle.type = 'button';
  toggle.className = 'ghost fold';
  const setExpanded = expanded => {
    card.classList.toggle('folded', !expanded);
    toggle.textContent = expanded ? '收起' : '展开';
    toggle.setAttribute('aria-label',toggle.textContent + title);
    toggle.setAttribute('aria-expanded',String(expanded));
  };
  toggle.onclick = () => {
    setExpanded(card.classList.contains('folded'));
    if (cfg) persistFolds();
    if (card.classList.contains('folded')) {
      if (card.querySelector('#vault-list')) maskVaultPasswords();
      updateFoldSummaries();
    }
  };
  head.append(summary,toggle);
  foldControls.push(setExpanded);
  setExpanded(true);
}


$('preview-files').onclick = async () => {
  const path = currentExtractPath();
  if (!listing || path !== listing.path || extractSelection().length !== 1) return toast('请先打开单个压缩包');
  const selection = listing.paged ? pageSelection() : listing.selectAll ? {} : {members:[...listing.selected]};
  $('preview-files').disabled = true;
  try {
    const dest = $('extract-dest').value.trim();
    // 预览只验证压缩包读取权限，不提前申请目标目录/写入权限。
    if (cfg?.canRequestAccess && !await ensureAccess({files:[path]})) return;
    if (!listing || path !== currentExtractPath() || dest !== $('extract-dest').value.trim()) return;
    const r = await api('/api/preview','POST',{path, dest,
      codepage:$('codepage').value,...cachedPasswordFor(path),...selection},60000);
    const scope = r.limited ? '仅检查前 5000 个文件，至少 ' : '发现 ';
    showAlert('覆盖清单', r.target + '\n' + scope + r.count + ' 个同名文件' +
      (r.count > r.paths.length ? '，仅列前 100 个' : '') + '。仅预览外层，实际以写入时为准。\n' + r.paths.join('\n'));
  } catch (err) { showAlert('无法预览',err.message); }
  finally { $('preview-files').disabled = false; }
};


function saveRetry(id,label,retry) {
  const area = $('save-retries');
  $('retry-' + id)?.remove();
  if (retry) {
    const btn = document.createElement('button');
    btn.id = 'retry-' + id;
    btn.className = 'ghost danger';
    btn.textContent = label + '未保存，点击重试';
    btn.onclick = retry;
    area.appendChild(btn);
  }
  area.hidden = !area.childElementCount;
}
function restoreFolds() {
  const mask = cfg?.settings?.foldedSettings ?? 24;
  foldControls.forEach((apply,i) => apply(!(mask & (1 << i))));
  updateFoldSummaries();
}
let foldVersion = 0;
function persistFolds() {
  const version = ++foldVersion;
  const foldedSettings = [...settingCards].reduce((mask,card,i) =>
    mask | (card.classList.contains('folded') ? 1 << i : 0),0);
  settingsSaveChain = settingsSaveChain.then(async () => {
    if (version !== foldVersion) return;
    try {
      const r = await api('/api/settings','POST',{foldedSettings});
      if (r.settings?.foldedSettings !== foldedSettings) throw Error();
      cfg.settings = r.settings;
      saveRetry('fold');
    } catch {
      if (version === foldVersion) saveRetry('fold','折叠状态',persistFolds);
    }
  });
}

// —— 职责：事件绑定与初始化 ——
$('open-path').addEventListener('input', invalidateListing);
$('open-path').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); onExtractPrimary(); }
});

// 点背景关闭复用 03-modal.js 的 MODAL_IDS，避免两处硬编码清单漂移；密码框除外——
// 密码流程必须用取消按钮明确退出，背景误触不应丢弃输入。
for (const id of MODAL_IDS) {
  if (id === 'pwd-modal') continue;
  $(id).addEventListener('mousedown', (e) => {
    if (e.target !== $(id)) return;
    if (id === 'alert-modal') $('alert-ok').click();
    else if (id === 'vault-edit-modal') closeVaultEdit();
    else if (id === 'backup-modal') $('backup-cancel').click();
    else if (id === 'size-confirm-modal') $('size-confirm-cancel').click();
    else if (id === 'download-history-modal') $('download-history-cancel').click();
    else $('browse-cancel').click();
  });
}


// 悬浮说明按视口夹取位置，支持触屏点按开关、键盘 Esc 关闭与读屏关联。
const helpButtons = [...document.querySelectorAll('.help')];
const closeHelpTips = (except) => {
  for (const other of helpButtons) {
    if (other === except) continue;
    other.classList.remove('help-open');
    other.setAttribute('aria-expanded', 'false');
  }
};
for (const [index, btn] of helpButtons.entries()) {
  const pop = btn.querySelector('.help-pop');
  pop.id = 'help-tip-' + (index + 1);
  btn.setAttribute('aria-describedby', pop.id);
  btn.setAttribute('aria-expanded', 'false');
  const place = () => {
    pop.style.visibility = 'hidden';
    pop.style.display = 'block';
    const r = btn.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight, pad = 12;
    const left = Math.max(pad, Math.min(r.left + r.width / 2 - w / 2, innerWidth - w - pad));
    const above = r.top - h - 10;
    const top = above >= pad ? above : Math.min(r.bottom + 10, innerHeight - h - pad);
    pop.style.left = left + 'px';
    pop.style.top = Math.max(pad, top) + 'px';
    pop.style.visibility = '';
    pop.style.display = '';
  };
  btn.addEventListener('mouseenter', place);
  btn.addEventListener('focus', () => { place(); btn.setAttribute('aria-expanded', 'true'); });
  btn.addEventListener('blur', () => {
    if (!btn.classList.contains('help-open')) btn.setAttribute('aria-expanded', 'false');
  });
  btn.addEventListener('click', e => {
    e.stopPropagation();
    const open = !btn.classList.contains('help-open');
    closeHelpTips(btn);
    btn.classList.toggle('help-open', open);
    btn.setAttribute('aria-expanded', String(open));
    if (open) place();
  });
  btn.addEventListener('keydown', e => {
    if (e.key === 'Escape' && (btn.classList.contains('help-open') || getComputedStyle(pop).display === 'block')) {
      e.preventDefault();
      e.stopPropagation();
      closeHelpTips();
      btn.blur();
    }
  });
}
document.addEventListener('click', () => closeHelpTips());
window.addEventListener('resize', () => closeHelpTips());

try {
  const lang = (navigator.language || '').toLowerCase();
  if (!lang.startsWith('zh')) document.title = 'YuZip';
} catch (e) {  }

// 业务控件只在本次网关配置通过校验、下拉和一次性选项就绪后解锁。
const accountSections = document.querySelectorAll('#panel-extract, #panel-create, #panel-tasks, #panel-settings .card');
function lockAccountSections(locked) {
  for (const section of accountSections) {
    section.toggleAttribute('inert', locked);
    section.setAttribute('aria-busy', String(locked));
  }
}
// 兼容尚不支持 inert 的旧版内嵌浏览器。
if (!('inert' in HTMLElement.prototype)) {
  for (const type of ['click', 'keydown', 'beforeinput', 'change', 'focusin']) {
    document.addEventListener(type, event => {
      if (!event.target.closest?.('[inert]')) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (type === 'focusin') event.target.blur();
    }, true);
  }
}

async function initializeAccount(request) {
  const status = $('config-status');
  const retry = $('config-retry');
  retry.hidden = true;
  status.classList.add('pending');
  $('config-message').textContent = startupPath ? '正在读取设置，随后打开压缩包…' : '正在读取当前账号设置…';
  try {
    const {config, error, redirecting} = await request;
    if (redirecting) return;
    if (error) throw Error(error);
    applyConfig(config);
    renderSettingsForm();
    resetOnceOptions();
    loadDefaults();
    restoreFolds();
  } catch (error) {
    cfg = null;
    $('config-message').textContent = '加载设置失败，文件操作已暂停。' + error.message;
    status.classList.remove('pending');
    retry.hidden = false;
    return;
  }
  status.hidden = true;
  lockAccountSections(false);
  loadRecoveries(true);
  if (activeTab === 'settings') { loadVault(); loadAuthorizations(); }
  else if (!startupPath) {
    // 空闲时预热设置页的密码库与授权状态，避免与首屏文件列表、后台任务恢复抢占请求。
    const preheat = () => {
      if (activeTab !== 'settings') { loadVault(true); loadAuthorizations(true); }
    };
    if (window.requestIdleCallback) requestIdleCallback(preheat, {timeout: 1500});
    else setTimeout(preheat, 200);
  }
  // 文件关联优先，避免恢复后台任务抢走焦点、打断仍在等待授权的打开操作。
  initFromUrl();
  if (activeTab === 'tasks') { startMonitor(); refreshDownloads(); }
  else resumeBackgroundJobs();
}

lockAccountSections(true);
const restoredTab = document.documentElement.dataset.startupTab;
if (restoredTab) {
  startupPath = null;
  showTab(restoredTab);
}
restoreFolds();
renderSources();
renderExtractChips();
$('config-retry').onclick = () => initializeAccount(window.loadStartupConfig());
const startupConfigRequest = window.startupConfig;
delete window.startupConfig;
const accountStartup = Promise.resolve().then(() => initializeAccount(startupConfigRequest));
accountStartup.then(() => {
  // 成功或已展示「加载设置失败」错误 UI 的拒绝都清除启动遮罩，避免后续普通报错覆盖错误提示。
  delete document.documentElement.dataset.starting;
}, (error) => {
  // 未预期的初始化异常先保留标记让 startupFailed 兜底接管，再异步抛出触发 window error。
  setTimeout(() => { throw error; }, 0);
  setTimeout(() => { delete document.documentElement.dataset.starting; }, 1000);
});
