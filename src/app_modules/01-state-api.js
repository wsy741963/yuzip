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

async function api(path, method = 'GET', payload = null, timeoutMs = 30000, signal = null) {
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
    err.needPassword = !!(data && data.needPassword);
    err.errorCode = (data && data.errorCode) || '';
    throw err;
  }
  if (!data || typeof data !== 'object') throw new Error('服务返回数据格式异常，请稍后重试');
  return data;
}
