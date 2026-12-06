import { TrimApp } from './vendor/trimjs.js';

const app = new TrimApp();
const $ = (id) => document.getElementById(id);
let cfg = null;
let listing = null;
let sources = [];
let vault = [];
// 本次会话刚打开的压缩包密码，解压时复用。
let sessionPassword = '';
let sessionPasswordEncoding = '';
// 密码框排队：避免多个操作同时要密码时回调串台。
let pendingQueue = [];
let pending = null;
// 按任务 ID 保存启动参数，避免并行任务密码串台。
const jobParams = new Map();

const BASE = (() => {
  const p = location.pathname.replace(/index\.html?$/i, '');
  return p.endsWith('/') ? p : p + '/';
})();

async function api(path, method = 'GET', payload = null) {
  const init = { method, headers: {} };
  if (payload) { init.headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(payload); }
  const r = await fetch(BASE + path.replace(/^\//, ''), init);
  let data = null;
  try { data = await r.json(); } catch (e) { data = null; }
  if (!r.ok || (data && data.ok === false)) {
    const err = new Error((data && data.error) || ('HTTP ' + r.status));
    err.needPassword = !!(data && data.needPassword);
    throw err;
  }
  return data || {};
}

/* ---------- 标签页 ---------- */
let activeTab = '';
function showTab(name) {
  const changed = activeTab !== name;
  activeTab = name;
  for (const t of document.querySelectorAll('.tab')) {
    const on = t.dataset.tab === name;
    t.classList.toggle('active', on);
    t.setAttribute('aria-selected', on ? 'true' : 'false');
  }
  for (const p of document.querySelectorAll('.panel')) p.hidden = (p.id !== 'panel-' + name);
  if (changed) window.scrollTo({ top: 0, behavior: 'smooth' });
  if (name === 'vault') loadVault();
  if (name === 'tasks') startMonitor();
}
for (const t of document.querySelectorAll('.tab')) t.onclick = () => showTab(t.dataset.tab);

/* ---------- 状态 / 提示 ----------
   顶栏不再有「运行中」标志；连接状态只在任务监测页（#conn-status）显示。 */
function setStatus(ok, text) {
  const el = $('conn-status');
  if (!el) return;
  el.hidden = ok;                       // 正常运行时不占地方
  el.textContent = ok ? '' : (text || '连接失败');
}
// 每 3 秒轻量探活，仅在连接异常时把状态写进任务监测页。
async function checkStatus() {
  if (document.hidden) return;   // 页面处于后台时无需显示任何内容
  try {
    await api('/api/ping');
    setStatus(true);
  } catch (e) {
    setStatus(false, '连接失败: ' + e.message);
  }
}
window.addEventListener('pagehide', () => {
  clearInterval(checkStatusTimer);
  stopMonitor();
});
const checkStatusTimer = setInterval(checkStatus, 3000);
let toastTimer = null;
function toast(msg) {
  const el = $('toast');
  el.textContent = msg; el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 4200);
}

// 复制到剪贴板：iframe 里 Clipboard API 常被禁用，回退到 textarea。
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

/* ---------- 密码输入框 ---------- */
// 主动打开密码框；确认后只记录到会话，不写入密码库。
async function askPassword(desc, onOk, path) {
  // 已有输入框打开时排队等待，而不是替换它。
  if (pending) { pendingQueue.push({ desc, onOk, path }); return; }
  pending = onOk;
  pending._path = path || '';
  $('pwd-desc').textContent = desc || '该压缩包已加密，请输入解压密码。';
  $('pwd-input').value = '';
  if ($('pwd-encoding')) $('pwd-encoding').value = '';
  // 密码库平时只在「密码库」页打开时才加载；从文件管理器右键「用雨压缩打开」直接进解压页，
  // 这里必须现拉一次，否则弹出的密码框看不到「从密码库选择」。
  await loadVault();
  const wrap = $('pwd-saved-wrap'), sel = $('pwd-saved');
  sel.innerHTML = '';
  if (vault.length) {
    const opt0 = document.createElement('option');
    opt0.value = ''; opt0.textContent = '手动输入';
    sel.appendChild(opt0);
    for (const v of vault) {
      const o = document.createElement('option');
      o.value = v.password;
      o.textContent = v.label + (v.path ? ' · ' + v.path.split('/').pop() : '');
      sel.appendChild(o);
    }
    wrap.hidden = false;
  } else {
    wrap.hidden = true;
  }
  $('pwd-modal').hidden = false;
  setTimeout(() => $('pwd-input').focus(), 30);
}
function closePrompt() {
  $('pwd-modal').hidden = true; pending = null;
  const next = pendingQueue.shift();
  if (next) askPassword(next.desc, next.onOk, next.path);
}
$('pwd-cancel').onclick = closePrompt;
$('pwd-input').onkeydown = (e) => { if (e.key === 'Enter') $('pwd-ok').click(); };
$('pwd-saved').onchange = () => {
  const v = $('pwd-saved').value;
  if (v) $('pwd-input').value = v;
};
$('pwd-ok').onclick = () => {
  const pwd = $('pwd-input').value;
  if (!pwd) { toast('请输入密码'); return; }
  const encoding = $('pwd-encoding') ? $('pwd-encoding').value : '';
  const fn = pending;
  $('pwd-modal').hidden = true; pending = null;
  if (fn) fn(pwd, encoding);
  // fn 可能已同步打开新输入框（密码被拒），别用队列里的下一个覆盖它。
  const next = pendingQueue.shift();
  if (next && !pending) askPassword(next.desc, next.onOk, next.path);
};

/* ---------- 密码库 ---------- */
async function loadVault() {
  try {
    const r = await api('/api/vault', 'POST', { action: 'list' });
    vault = r.items || [];
    renderVault();
  } catch (e) { toast('密码库读取失败: ' + e.message); }
}
function renderVault() {
  const box = $('vault-list');
  box.innerHTML = '';
  if (!vault.length) {
    box.innerHTML = '<p class="muted empty">还没有保存的密码。请在上方添加常用密码；加密包需要密码时也可在弹窗中直接选用。</p>';
    return;
  }
  for (const v of vault) {
    const row = document.createElement('div');
    row.className = 'vault-row';
    const name = document.createElement('span');
    name.className = 'vault-name';
    name.textContent = v.label || '未命名';
    const pw = document.createElement('span');
    pw.className = 'vault-pw muted';
    pw.textContent = '••••••';
    const path = document.createElement('span');
    path.className = 'vault-path muted';
    // 只显示包名，完整路径放进提示，长路径不会把开头的 / 挤到末尾。
    const full = v.path || '';
    path.textContent = full ? full.split('/').filter(Boolean).pop() : '';
    path.title = full;
    const eye = document.createElement('button');
    eye.className = 'ghost icon'; eye.textContent = '👁'; eye.title = '显示/隐藏';
    eye.onclick = () => { pw.textContent = pw.textContent === '••••••' ? v.password : '••••••'; };
    const del = document.createElement('button');
    del.className = 'ghost icon'; del.textContent = '✕'; del.title = '删除';
    del.onclick = async () => {
      try { await api('/api/vault', 'POST', { action: 'delete', id: v.id }); await loadVault(); toast('已删除'); }
      catch (e) { toast('删除失败: ' + e.message); }
    };
    row.append(name, pw, path, eye, del);
    box.appendChild(row);
  }
}
async function savePassword(password, label, path) {
  try {
    await api('/api/vault', 'POST', { action: 'save', password, label, path });
    await loadVault();
  } catch (e) { /* 非致命错误：操作本身已成功 */ }
}
$('btn-vault-add').onclick = async () => {
  const pw = $('vault-pass').value;
  if (!pw) { toast('请输入密码'); return; }
  await savePassword(pw, $('vault-label').value.trim(), '');
  $('vault-pass').value = ''; $('vault-label').value = '';
  toast('已保存到密码库');
};

/* ---------- 配置 ---------- */
async function loadConfig() {
  try {
    cfg = await api('/api/config');
    setStatus(true);
    // 解压与压缩共用后端同一份代码页列表。
    const buildCodepages = (sel) => {
      sel.innerHTML = '';
      for (const c of cfg.codepages) {
        const o = document.createElement('option'); o.value = c.value; o.textContent = c.label; sel.appendChild(o);
      }
    };
    buildCodepages($('codepage'));
    buildCodepages($('archive-codepage'));
    // 密码编码复用同一份列表（含 GB18030），首项换成更贴合密码场景的标签。
    const buildPwdEncodings = (sel) => {
      if (!sel) return;
      sel.innerHTML = '';
      for (const c of cfg.codepages) {
        const o = document.createElement('option');
        o.value = c.value;
        o.textContent = c.value === '' ? 'UTF-8（默认）' : c.label;
        sel.appendChild(o);
      }
    };
    buildPwdEncodings($('pwd-encoding'));
    // 压缩页的「密码编码」：非 UTF-8 时走自研 AES 写入器按所选编码派生密钥。
    buildPwdEncodings($('archive-pwd-encoding'));
    const fmt = $('archive-fmt'); fmt.innerHTML = '';
    for (const f of cfg.formats) {
      const o = document.createElement('option'); o.value = f; o.textContent = f; fmt.appendChild(o);
    }
    $('archive-fmt').title = '仅解压：' + cfg.extractOnly.join(', ');
    await loadVault();
  } catch (e) { setStatus(false, '连接失败: ' + e.message); }
}

function initFromUrl() {
  const p = new URLSearchParams(location.search).get('path');
  if (p) {
    $('open-path').value = p;
    $('path-hint').textContent = '已从文件管理器打开';
    showTab('extract');
    doList();
  }
}

// 主动设置密码：只记录到会话，供随后的打开/解压使用。
$('btn-set-password').onclick = () => {
  askPassword('可输入密码，或选择密码库中的密码；不需要密码的压缩包会忽略。',
    (pwd, encoding) => {
      sessionPassword = pwd;
      sessionPasswordEncoding = encoding || '';
      updatePasswordHint();
      toast('密码已设置，打开或解压时将使用');
    }, $('open-path').value.trim());
};
function updatePasswordHint() {
  const hint = $('password-hint');
  if (!hint) return;
  hint.textContent = sessionPassword ? '已设置解压密码' : '未设置：加密包会在需要时提示';
}

/* ---------- 通用提示弹窗 ---------- */
let alertOnClose = null;
function showAlert(title, message, onClose) {
  $('alert-title').textContent = title || '提示';
  $('alert-message').textContent = message || '';
  alertOnClose = onClose || null;
  $('alert-modal').hidden = false;
}
$('alert-ok').onclick = () => {
  $('alert-modal').hidden = true;
  const cb = alertOnClose; alertOnClose = null;
  if (cb) cb();
};

// 列表中确实有加密条目时才使用主动设置的密码。
function listingHasEncryption() {
  return !!(listing && (listing.entries || []).some(
    e => String(e.Encrypted || '').trim().toUpperCase() === '+'));
}
// 文件名未加密时看不到 Encrypted 标志，保留主动设置的密码即可。

/* ---------- 文件列表 ---------- */
async function doList(password) {
  const path = $('open-path').value.trim();
  if (!path) { toast('请先填写压缩包路径'); return; }
  // 用新密码重试；若结果不需要密码说明是误设。
  const useSession = !password && !!sessionPassword;
  try {
    listing = await api('/api/list', 'POST', {
      path, codepage: $('codepage').value, password: password || sessionPassword || ''
    });
    if (useSession && !listingHasEncryption()) {
      // 主动设置的密码对非加密包无意义，清除以免干扰后续解压。
      sessionPassword = ''; sessionPasswordEncoding = '';
      updatePasswordHint();
    }
    renderListing();
    if (listing.autoUnlocked) toast('已用密码库中的密码打开');
  } catch (e) {
    if (e.needPassword) {
      askPassword(e.message, (pwd, encoding) => {
        sessionPasswordEncoding = encoding || '';
        doList(pwd);
      }, path);
      return;
    }
    // 非压缩包等不合法文件：弹窗明确提示，并中止后续操作。
    if (e.message && e.message.indexOf('无法识别该文件为压缩包') >= 0) {
      showAlert('无法打开', e.message + '。请选择压缩包文件。');
      listing = null;
      renderListing();
      return;
    }
    toast('打开失败: ' + e.message);
  }
}

function humanSize(n) {
  const v = Number(n);
  if (!v) return '';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0, x = v;
  while (x >= 1024 && i < u.length - 1) { x /= 1024; i++; }
  return (i === 0 ? x : x.toFixed(x >= 10 ? 0 : 1)) + ' ' + u[i];
}

let treeRoot = null;

// 根据扁平成员列表建树；省略的中间文件夹从路径各部分推断。
function buildEntryTree(entries) {
  const root = { name: '', path: '', folder: true, entry: null, children: new Map(), _expanded: true };
  for (const e of entries) {
    const full = (e.Path || '').replace(/\\/g, '/');
    const parts = full.split('/').filter(Boolean);
    let node = root, acc = '';
    parts.forEach((part, i) => {
      acc = acc ? acc + '/' + part : part;
      const isLast = i === parts.length - 1;
      let child = node.children.get(part);
      if (!child) {
        child = { name: part, path: acc, folder: isLast ? !!e.Folder : true,
                  entry: isLast ? e : null, children: new Map(), _expanded: true };
        node.children.set(part, child);
      } else if (isLast && e.Folder) {
        child.folder = true; child.entry = e;
      }
      node = child;
    });
  }
  return root;
}
function treePaths(node, out) {
  out.push(node.path);
  for (const c of node.children.values()) treePaths(c, out);
  return out;
}
function allTreePaths() {
  const out = [];
  for (const c of treeRoot.children.values()) treePaths(c, out);
  return out;
}
function treeCheckedState(node, selectedSet) {
  const set = selectedSet || new Set(listing.selected);
  if (!node.children.size) return set.has(node.path) ? 'checked' : 'unchecked';
  let total = 0, hits = 0;
  (function walk(n) {
    total++;
    if (set.has(n.path)) hits++;
    for (const c of n.children.values()) walk(c);
  })(node);
  return hits === 0 ? 'unchecked' : (hits === total ? 'checked' : 'partial');
}
function displayName(node) {
  const e = node.entry;
  if (e && e.FixedPath && $('codepage').value) {
    const parts = e.FixedPath.split('/').filter(Boolean);
    return parts[parts.length - 1] || node.name;
  }
  return node.name;
}
function nodeSize(node) {
  let s = node.entry ? (Number(node.entry.Size) || 0) : 0;
  if (!s) for (const c of node.children.values()) s += nodeSize(c);
  return s;
}
function setNodeChecked(node, checked) {
  const paths = treePaths(node, []);
  const set = new Set(listing.selected);
  for (const p of paths) checked ? set.add(p) : set.delete(p);
  listing.selected = [...set];
  renderTree();
}
function renderTreeNode(node, container, depth, selectedSet) {
  const row = document.createElement('div');
  row.className = 'file-row tree-row';
  row.style.paddingLeft = (6 + depth * 16) + 'px';
  const sel = document.createElement('input'); sel.type = 'checkbox';
  const st = treeCheckedState(node, selectedSet);
  sel.checked = st === 'checked'; sel.indeterminate = st === 'partial';
  sel.onchange = () => setNodeChecked(node, sel.checked);
  row.appendChild(sel);
  const tog = document.createElement('span'); tog.className = 'tree-toggle';
  if (node.children.size) {
    tog.textContent = node._expanded ? '▾' : '▸';
    tog.onclick = () => { node._expanded = !node._expanded; renderTree(); };
  }
  row.appendChild(tog);
  const name = document.createElement('span');
  name.className = 'file-name' + (node.folder ? ' folder' : '') + (node.entry && node.entry.Garbled ? ' bad' : '');
  name.textContent = displayName(node);
  // 超长名字折行，悬停时用原生提示显示完整路径。
  name.title = node.path || displayName(node);
  name.onclick = () => { sel.checked = !sel.checked; sel.onchange(); };
  row.appendChild(name);
  const sz = document.createElement('span'); sz.className = 'file-size muted';
  sz.textContent = humanSize(nodeSize(node));
  row.appendChild(sz);
  container.appendChild(row);
  if (node.children.size && node._expanded) {
    const kids = [...node.children.values()];
    kids.sort((a, b) => (b.folder - a.folder) || a.name.localeCompare(b.name));
    for (const c of kids) renderTreeNode(c, container, depth + 1, selectedSet);
  }
}
function renderTree() {
  const fl = $('filelist'); const top = fl.scrollTop;
  fl.innerHTML = '';
  const selectedSet = new Set(listing && listing.selected || []);
  const kids = [...treeRoot.children.values()];
  kids.sort((a, b) => (b.folder - a.folder) || a.name.localeCompare(b.name));
  for (const c of kids) renderTreeNode(c, fl, 0, selectedSet);
  fl.scrollTop = top;
  $('btn-extract').disabled = !listing || !listing.entries || !listing.entries.length;
  updateSelCount();
}

function renderListing() {
  if (!listing) {
    $('list-card').hidden = true;
    treeRoot = null;
    $('filelist').innerHTML = '';
    $('list-summary').textContent = '';
    $('btn-extract').disabled = true;
    $('sel-count').textContent = '未选择时解压全部内容';
    return;
  }
  listing.selected = listing.selected || [];
  // 只在列表原本隐藏时滚动，重新渲染不打断当前滚动位置。
  const justOpened = $('list-card').hidden;
  $('list-card').hidden = false;
  if (justOpened) {
    requestAnimationFrame(() => {
      const card = $('list-card');
      if (card && card.scrollIntoView) card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    });
  }
  const fmt = listing.format ? (' · ' + listing.format.toUpperCase()) : (listing.zip ? ' · ZIP' : '');
  $('list-summary').textContent = `${listing.count} 项${fmt}`;
  treeRoot = buildEntryTree(listing.entries);
  renderTree();
  if (listing.guessedCodepage && !$('codepage').value) {
    $('codepage').value = listing.guessedCodepage;
    toast(`检测到非 UTF-8 文件名，已按 ${listing.guessedCodepage.toUpperCase()} 还原`);
  } else if (listing.suggestCodepage && !$('codepage').value) {
    toast('检测到乱码文件名，可在「文件名编码」里选择 GBK 后重新打开');
  }
}

function updateSelCount() {
  const n = (listing && listing.selected) ? listing.selected.length : 0;
  $('sel-count').textContent = n ? `已选 ${n} 项` : '未选择时解压全部内容';
}
$('sel-all').onchange = () => {
  if (!listing || !treeRoot) return;
  listing.selected = $('sel-all').checked ? allTreePaths() : [];
  renderTree();
};

/* ---------- 来源 ---------- */
const sourceStats = {};   // 路径 -> {size, files, dir, error}
async function loadSourceStats() {
  if (!sources.length) return;
  try {
    const r = await api('/api/stat', 'POST', { paths: sources });
    for (const it of (r.items || [])) sourceStats[it.path] = it;
    renderSources();
  } catch (e) { /* 统计信息只是装饰；没有它们列表依然可用 */ }
}
function renderSources() {
  const c = $('src-chips'); c.innerHTML = '';
  sources.forEach((s, i) => {
    const chip = document.createElement('span'); chip.className = 'chip';
    const name = document.createElement('span'); name.className = 'chip-name';
    name.textContent = s.split('/').pop() || s;
    chip.appendChild(name);
    const st = sourceStats[s];
    const meta = document.createElement('span'); meta.className = 'chip-meta muted';
    if (st && !st.error) {
      meta.textContent = humanSize(st.size) + (st.dir ? ' · ' + st.files + ' 个文件' : '');
    } else if (st && st.error) {
      meta.textContent = '不可读';
    }
    chip.appendChild(meta);
    const x = document.createElement('span'); x.className = 'chip-x'; x.textContent = '×';
    x.onclick = () => { sources.splice(i, 1); delete sourceStats[s]; renderSources(); };
    chip.appendChild(x); c.appendChild(chip);
  });
  syncArchiveButton();
}

// 有来源标签或已键入路径时启用「开始压缩」。
function syncArchiveButton() {
  const ready = sources.length > 0 || !!($('src-path').value || '').trim();
  $('btn-archive').disabled = !ready;
}

function currentDir() {
  // 默认存放位置：第一个来源所在目录 → 用户主目录 → 第一个存储卷。
  const first = sources[0] || '';
  if (first && first.includes('/')) return first.substring(0, first.lastIndexOf('/'));
  return (cfg && cfg.home) || '/vol1/1000';
}

function defaultOut() {
  const first = sources[0] || '';
  const base = first.split('/').pop().replace(/\.[^.]+$/, '') || 'archive';
  return currentDir() + '/' + base + '.' + $('archive-fmt').value;
}

/* ---------- 任务 ---------- */
const seenJobs = new Set();   // 已报告为完成的任务（用于提示/角标）
let monitorTimer = null;      // 面板打开时轮询任务列表
// 首次同步只对齐状态：此时后端还留着上次会话完成的任务，不能再弹一遍提示。
let firstTaskSync = true;

function describe(j) {
  const r = j.result || {};
  if (j.cancelled) return '已停止';
  if (j.done && !j.ok) return '失败: ' + (j.error || '未知错误');
  if (r.dest) {
    const enc = r.filenameEncoding ? `，文件名按 ${r.filenameEncoding.toUpperCase()} 还原` : '';
    const main = `已解压 ${r.files != null ? r.files + ' 个文件' : '内容'}到 ${r.dest}${enc}`;
    // note 里是「全部跳过 / 只有空文件夹」这类补充说明，跟在主句后面。
    return r.note ? `${main}；${r.note}` : main;
  }
  if (r.output) {
    const parts = [`已生成 ${r.output}`];
    if (r.volumes) parts.push(`共 ${r.volumes} 个分卷`);
    // 压缩包因同名被改名时会带上这个说明。
    const main = parts.join('，');
    return r.note ? `${main}；${r.note}` : main;
  }
  return '完成';
}

function jobStatus(j) {
  if (j.queued && !j.done) return { text: '排队中', cls: 'queued' };
  if (!j.done) return { text: '进行中', cls: 'running' };
  if (j.cancelled || (j.error && j.error.indexOf('已取消') >= 0)) return { text: '已停止', cls: 'cancelled' };
  if (j.ok) return { text: '完成', cls: 'done' };
  if (j.needPassword) return { text: '需要密码', cls: 'failed' };
  return { text: '失败', cls: 'failed' };
}

function fmtElapsed(sec) {
  if (!sec && sec !== 0) return '';
  if (sec < 60) return sec + ' 秒';
  return Math.floor(sec / 60) + ' 分 ' + Math.round(sec % 60) + ' 秒';
}

function taskRow(j, expanded) {
  const st = jobStatus(j);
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
  const fill = document.createElement('div');
  fill.className = 'task-fill' + (j.cancelled ? ' cancelled' : '');
  fill.style.width = (j.progress || 0) + '%';
  bar.appendChild(fill);

  const meta = document.createElement('div');
  meta.className = 'task-meta muted';
  const pct = Math.round(j.progress || 0);
  meta.textContent = pct + '%' + (j.started ? ' · 用时 ' + fmtElapsed(j.elapsed) : '') +
    (j.done ? '' : ' · 正在处理，可随时停止');

  const detail = document.createElement('div');
  detail.className = 'task-detail';
  detail.textContent = describe(j);

  const actions = document.createElement('div');
  actions.className = 'task-actions';
  const logToggle = document.createElement('button');
  logToggle.className = 'ghost'; logToggle.type = 'button';
  logToggle.textContent = row.classList.contains('expanded') ? '收起输出' : '查看输出';
  logToggle.onclick = () => {
    const expanded = row.classList.toggle('expanded');
    logToggle.textContent = expanded ? '收起输出' : '查看输出';
    if (expanded) { const pre = row.querySelector('.task-console'); if (pre) pre.scrollTop = pre.scrollHeight; }
  };
  actions.appendChild(logToggle);
  // 点复制时按需从服务端取完整日志（列表轮询只回传末尾片段）。
  const copy = document.createElement('button');
  copy.className = 'ghost'; copy.type = 'button';
  copy.textContent = '复制输出';
  copy.onclick = async () => {
    let lines = j.log || [];
    try {
      const r = await api('/api/job/log?id=' + encodeURIComponent(j.id));
      if (r && Array.isArray(r.log) && r.log.length) lines = r.log;
    } catch (e) { /* 取不到完整日志时退回列表里的末尾片段 */ }
    const text = lines.length ? lines.join('\n') : (j.error || '');
    if (!text) { toast('暂无可复制的输出'); return; }
    copyText(text).then(() => toast('输出已复制')).catch(() => toast('复制失败，请长按输出内容手动复制'));
  };
  actions.appendChild(copy);
  if (!j.done) {
    const stop = document.createElement('button');
    stop.className = 'ghost danger'; stop.type = 'button';
    stop.textContent = '停止任务';
    stop.onclick = async () => {
      try { await api('/api/cancel', 'POST', { id: j.id }); toast('已请求停止'); refreshTasks(); }
      catch (e) { toast('停止失败: ' + e.message); }
    };
    actions.appendChild(stop);
  }

  // 每个任务一个独立控制台。
  const console_ = document.createElement('pre');
  console_.className = 'task-console';
  console_.textContent = (j.log && j.log.length) ? j.log.join('\n') : (j.error || '暂无输出');

  row.append(head, bar, meta, detail, actions, console_);
  return row;
}

async function refreshTasks() {
  try {
    const r = await api('/api/jobs');
    const jobs = r.jobs || [];
    const running = jobs.filter(j => !j.done && !j.queued).length;
    const badge = $('task-badge');
    badge.hidden = running === 0;
    badge.textContent = running;
    $('tasks-empty').hidden = jobs.length > 0;
    const qi = $('queue-info');
    if (qi) qi.textContent = r.max ? `· 并行上限 ${r.max}${r.queued ? ' · 排队 ' + r.queued : ''}` : '';
    const pl = $('parallel-limit');
    if (pl && r.max && Number(pl.value) !== r.max) pl.value = r.max;
    const list = $('task-list');
    // 后端只保留 JOB_MAX 个任务，同步清理前端参数。
    const liveIds = new Set(jobs.map(j => j.id));
    for (const key of jobParams.keys()) if (!liveIds.has(key)) jobParams.delete(key);

    // 列表每秒重建，记住各控制台的展开状态与滚动位置。
    const logState = {};
    for (const row of list.querySelectorAll('.task-row.expanded')) {
      const pre = row.querySelector('.task-console');
      if (!pre) continue;
      logState[row.dataset.id] = {
        top: pre.scrollTop,
        follow: pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 24,
      };
    }
    list.innerHTML = '';
    for (const j of jobs) {
      const s = logState[j.id];
      const row = taskRow(j, !!s);
      list.appendChild(row);
      if (s) {
        const pre = row.querySelector('.task-console');
        // 插入后才能取到 scrollHeight。
        pre.scrollTop = s.follow ? pre.scrollHeight : s.top;
      }
    }

    for (const j of jobs) {
      if (j.done && !seenJobs.has(j.id)) {
        seenJobs.add(j.id);
        // 打开应用时把历史任务静默登记为已提示，避免每次重开都重放「任务完成」。
        // 但需要密码的任务不能静默跳过：它正卡着等输入，重开后也要弹框（用户取消后才不再弹）。
        if (firstTaskSync && !(j.needPassword && !j.ok)) continue;
        if (j.needPassword && !j.ok) {
          // 按任务自己的 ID 取回参数，避免并行任务密码串台。
          const params = jobParams.get(j.id) || {};
          const payload = params.payload;
          const taskPath = (payload && (payload.path || (payload.sources || [])[0])) || '';
          askPassword(j.error, (pwd, encoding) => {
            sessionPassword = pwd;
            sessionPasswordEncoding = encoding || '';
            if (params.endpoint && payload) {
              startJob(params.endpoint, Object.assign({}, payload, {
                password: pwd, passwordEncoding: encoding || ''
              }), params.title);
            }
          }, taskPath);
        } else {
          toast(j.ok ? '任务完成: ' + (j.title || j.kind) : (j.cancelled ? '任务已停止' : '任务失败: ' + (j.error || '')));
        }
      }
    }
    firstTaskSync = false;   // 之后完成的任务才需要提示
    return jobs;
  } catch (e) { /* 监控并非关键功能 */ }
  return [];
}

function anyActiveJobs(jobs) {
  return (jobs || []).some(j => !j.done);
}
function stopMonitor() {
  if (monitorTimer) { clearInterval(monitorTimer); monitorTimer = null; }
}
// 有任务运行时轮询，全空闲且已离开则停止。
async function monitorTick() {
  if (document.hidden) return;              // 标签页在后台：跳过本次轮询
  try {
    const jobs = await refreshTasks();
    if (activeTab !== 'tasks' && !anyActiveJobs(jobs)) stopMonitor();
  } catch (e) { /* 非关键错误 */ }
}
function startMonitor() {
  if (monitorTimer) return;
  refreshTasks();
  monitorTimer = setInterval(monitorTick, 1000);
}

async function startJob(endpoint, payload, title) {
  try {
    const r = await api(endpoint, 'POST', Object.assign({}, payload, { title }));
    if (r.id) jobParams.set(r.id, { endpoint, payload, title });
    startMonitor();
    refreshTasks();
    return r.id;
  } catch (e) {
    if (e.needPassword) {
      askPassword(e.message, (pwd, encoding) => {
        sessionPassword = pwd;
        sessionPasswordEncoding = encoding || '';
        startJob(endpoint, Object.assign({}, payload, {
          password: pwd, passwordEncoding: encoding || ''
        }), title);
      }, payload.path || (payload.sources || [])[0] || '');
      return null;
    }
    toast('启动失败: ' + e.message);
    return null;
  }
}

function runJob(endpoint, payload, title) {
  return startJob(endpoint, payload, title);
}

/* ---------- 事件绑定 ---------- */
// 覆盖与自动重命名互斥：同一个同名文件不可能既被覆盖又被改名。
$('overwrite').addEventListener('change', (e) => {
  if (e.target.checked) $('auto-rename').checked = false;
});
$('auto-rename').addEventListener('change', (e) => {
  if (e.target.checked) $('overwrite').checked = false;
});
// 压缩页同理：输出文件已存在时，要么覆盖、要么改名，两者只能选一个。
$('ar-overwrite').addEventListener('change', (e) => {
  if (e.target.checked) $('ar-auto-rename').checked = false;
});
$('ar-auto-rename').addEventListener('change', (e) => {
  if (e.target.checked) $('ar-overwrite').checked = false;
});

$('btn-list').onclick = () => doList();
$('codepage').onchange = () => { if ($('open-path').value.trim()) doList(sessionPassword); };

$('btn-extract').onclick = async () => {
  const path = $('open-path').value.trim();
  if (!path) { toast('请先打开一个压缩包'); return; }
  // 解压前先探测格式，非压缩包直接提示并中止。
  try {
    await api('/api/probe', 'POST', { path });
  } catch (e) {
    showAlert('无法解压', e.message + '。已中止操作。');
    return;
  }
  // 主动设置的密码随列表一起提交，后端确认需要时才用。
  const members = (listing && listing.selected && listing.selected.length) ? listing.selected : null;
  const payload = {
    path, dest: $('extract-dest').value.trim() || null,
    codepage: $('codepage').value, overwrite: $('overwrite').checked,
    autoRename: $('auto-rename').checked,
    threads: Number($('ex-threads').value), members,
    password: sessionPassword || '',
    passwordEncoding: sessionPasswordEncoding || ''
  };
  runJob('/api/extract', payload, '解压 ' + path.split('/').pop());
};

function addSourcesFromInput() {
  const vals = $('src-path').value.split(',').map(s => s.trim()).filter(Boolean);
  if (!vals.length) return;
  sources = [...new Set([...sources, ...vals])];
  $('src-path').value = ''; renderSources();
  loadSourceStats();
}
$('btn-add-src').onclick = addSourcesFromInput;
$('src-path').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') { e.preventDefault(); addSourcesFromInput(); }
});
$('src-path').addEventListener('input', syncArchiveButton);
$('archive-fmt').onchange = syncArchiveButton;
$('btn-archive').onclick = async () => {
  const pwd = $('archive-password').value || null;
  const out = $('archive-out').value.trim();
  const typed = $('src-path').value.split(',').map(s => s.trim()).filter(Boolean);
  const allSources = [...new Set([...sources, ...typed])];
  if (!allSources.length) { toast('请先添加要压缩的文件或文件夹'); return; }
  if (pwd && $('save-archive-pwd').checked) await savePassword(pwd, '压缩包密码', out || defaultOut());
  runJob('/api/archive', {
    sources: allSources, output: out || defaultOut(), fmt: $('archive-fmt').value,
    level: Number($('level').value), threads: Number($('ar-threads').value),
    volume: $('volume').value, password: pwd,
    passwordEncoding: $('archive-pwd-encoding') ? $('archive-pwd-encoding').value : '',
    utf8: $('archive-codepage').value === 'utf-8',
    archiveCodepage: $('archive-codepage').value,
    overwrite: $('ar-overwrite').checked,
    autoRename: $('ar-auto-rename').checked
  }, '压缩 ' + allSources.length + ' 项');
};
$('btn-clear-tasks').onclick = async () => {
  try { await api('/api/jobs/clear', 'POST', {}); renderTaskList(); toast('已清除'); }
  catch (e) { toast('清除失败: ' + e.message); }
};
$('parallel-limit').onchange = async () => {
  try {
    const n = Number($('parallel-limit').value);
    await api('/api/parallel', 'POST', { action: 'set', max: n });
    toast('并行任务数已设为 ' + n);
    refreshTasks();
  } catch (e) { toast('设置失败: ' + e.message); }
};
function renderTaskList() { refreshTasks(); }

/* ---------- fnOS 文件选择器 ---------- */
async function pickInto(target, directory, append) {
  let picked;
  try {
    picked = await app.pickFile({ multiple: false, directory: !!directory });
  } catch (e) {
    // 选择器本身没打开（而非用户取消）：调用方会退回内置路径浏览器。
    toast('打开选择器失败，请手动输入路径');
    return null;
  }
  if (picked && picked.length) {
    if (append) {
      const vals = target.value.split(',').map(s => s.trim()).filter(Boolean);
      target.value = [...new Set([...vals, picked[0]])].join(', ');
    } else {
      target.value = picked[0];
    }
  }
  // 用户手动关闭选择器：返回 undefined，不再补弹另一个选择框。
  return picked && picked[0];
}
/* ---------- 应用内路径浏览器 ----------
   内置的后备方案，处处可用（包括手机应用），同时支持
   文件和目录：输入路径，点击文件夹进入，点击「选择」使用
   当前路径。上面在可用时会优先使用原生 fnOS 选择器。 */
let browseTarget = null;
let browsePath = '';
async function openBrowser(target, startPath) {
  browseTarget = target;
  browsePath = (startPath || target.value.trim().split('/').slice(0, -1).join('/') || (cfg && cfg.home) || '');
  $('browse-modal').hidden = false;
  await renderBrowser(browsePath);
}
async function renderBrowser(path) {
  $('browse-list').textContent = '加载中…';
  try {
    const r = await api('/api/browse', 'POST', { path: path || '' });
    browsePath = r.path;
    $('browse-path').value = r.path;
    $('browse-crumb').textContent = r.path;
    const list = $('browse-list'); list.innerHTML = '';
    if (r.path !== '/') {
      const up = document.createElement('button');
      up.className = 'browse-item browse-up'; up.type = 'button';
      up.textContent = '↑ 上级目录';
      up.onclick = () => renderBrowser(r.path.split('/').slice(0, -1).join('/') || '/');
      list.appendChild(up);
    }
    if (!r.entries.length) {
      const empty = document.createElement('p'); empty.className = 'muted empty';
      empty.textContent = '此目录下没有可访问的子文件夹'; list.appendChild(empty);
    }
    for (const e of r.entries) {
      const b = document.createElement('button');
      b.className = 'browse-item'; b.type = 'button';
      b.textContent = '📁 ' + e.name;
      b.onclick = () => renderBrowser(e.path);
      list.appendChild(b);
    }
  } catch (err) {
    $('browse-list').innerHTML = '';
    const p = document.createElement('p'); p.className = 'empty'; p.textContent = err.message;
    $('browse-list').appendChild(p);
  }
}
$('browse-cancel').onclick = () => { $('browse-modal').hidden = true; browseTarget = null; };
$('browse-ok').onclick = () => {
  const value = $('browse-path').value.trim() || browsePath;
  if (browseTarget) browseTarget.value = value;
  if (browseTarget === $('src-path')) renderSources();
  $('browse-modal').hidden = true; browseTarget = null;
};
// 有原生选择器时优先使用，但始终显示应用内浏览器按钮，手机上也能选。
for (const [btnId, target, isDir] of [
  ['btn-pick', $('open-path'), false],
  ['btn-pick-src', $('src-path'), true],
  ['btn-pick-dest', $('extract-dest'), true],
  ['btn-pick-out', $('archive-out'), true],
]) {
  const btn = $(btnId);
  if (!btn) continue;
  if (typeof app.pickFile === 'function' && btnId !== 'btn-pick-out') {
    btn.onclick = () => pickInto(target, isDir, btnId === 'btn-pick-src').then(p => {
      // 只有原生选择器没打开时才退回内置浏览器；用户手动关闭就不再弹框。
      if (p === null) openBrowser(target, target.value);
    });
  } else {
    btn.onclick = () => openBrowser(target, target.value);
  }
}

/* ---------- 键盘与遮罩关闭 ---------- */
// Esc 关闭最上层弹窗，密码框沿用 closePrompt（会接着处理排队请求）。
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  if (!$('browse-modal').hidden) { $('browse-cancel').click(); return; }
  if (!$('alert-modal').hidden) { $('alert-ok').click(); return; }
  if (!$('pwd-modal').hidden) { closePrompt(); }
});
// 路径框回车直接打开。
$('open-path').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') { e.preventDefault(); doList(); }
});
// 点遮罩关闭；密码框不参与，取消要连带处理排队请求。
for (const id of ['alert-modal', 'browse-modal']) {
  $(id).addEventListener('mousedown', (e) => {
    if (e.target !== $(id)) return;
    if (id === 'alert-modal') $('alert-ok').click();
    else $('browse-cancel').click();
  });
}

loadConfig();
initFromUrl();
renderSources();
