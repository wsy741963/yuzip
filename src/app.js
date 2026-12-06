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
  const tabs = [...document.querySelectorAll('.tab')];
  for (const t of tabs) {
    const on = t.dataset.tab === name;
    t.classList.toggle('active', on);
    t.setAttribute('aria-selected', on ? 'true' : 'false');
    t.tabIndex = on ? 0 : -1;  // 只有当前标签进入 Tab 序列，方向键在组内切换。
  }
  for (const p of document.querySelectorAll('.panel')) {
    const on = p.id === 'panel-' + name;
    p.hidden = !on;
    p.setAttribute('aria-hidden', on ? 'false' : 'true');
  }
  const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (changed) window.scrollTo({ top: 0, behavior: reduce ? 'auto' : 'smooth' });
  if (name === 'vault') loadVault();
  if (name === 'tasks') startMonitor();
}
for (const t of document.querySelectorAll('.tab')) {
  t.onclick = () => showTab(t.dataset.tab);
  // 左右方向键在标签间循环切换，符合 tablist 的键盘约定。
  t.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
    const tabs = [...document.querySelectorAll('.tab')];
    const i = tabs.indexOf(t);
    const next = tabs[(i + (e.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
    e.preventDefault();
    showTab(next.dataset.tab);
    next.focus();
  });
}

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
let pwdTrigger = null;  // 打开密码框前的焦点元素，关闭后归还，键盘用户焦点不掉到页面根部。
async function askPassword(desc, onOk, path, mode) {
  // 已有输入框打开时排队等待，而不是替换它。
  if (pending) { pendingQueue.push({ desc, onOk, path, mode }); return; }
  pending = onOk;
  pending._path = path || '';
  pending._mode = mode || 'extract';
  if (!pendingQueue.length) pwdTrigger = document.activeElement;
  const archiveMode = pending._mode === 'archive';
  $('pwd-title').textContent = archiveMode ? '设置压缩密码' : '密码设置';
  $('pwd-input').placeholder = archiveMode ? '压缩密码' : '解压密码';
  $('pwd-desc').textContent = desc || (archiveMode ? '设置压缩密码；留空则不加密。' : '该压缩包已加密，请输入解压密码。');
  $('pwd-ok').textContent = archiveMode ? '应用' : '确定';
  // 压缩场景回填已配置的密码与编码，重开弹窗时能直接看到当前设置；解压场景每次留空。
  $('pwd-input').value = archiveMode ? (archivePwd || '') : '';
  const pwdEnc = $('pwd-encoding');
  const caps = archiveMode ? formatCapabilities($('archive-fmt').value) : null;
  if (pwdEnc) {
    // 解压场景重置为自动；压缩场景按当前格式决定是否允许自定义密码编码。
    pwdEnc.disabled = archiveMode ? !caps.passwordEncoding : false;
    pwdEnc.value = archiveMode ? (archivePwdEnc || '') : '';
    const pwdEncWrap = pwdEnc.parentElement;
    if (pwdEncWrap) pwdEncWrap.classList.toggle('is-muted', pwdEnc.disabled);
    pwdEnc.title = pwdEnc.disabled ? '非 ZIP 格式的密码固定按 UTF-8 处理，无需选择编码' : '';
  }
  const pwdEncHint = $('pwd-encoding-hint');
  if (pwdEncHint) {
    pwdEncHint.textContent = archiveMode && !caps.passwordEncoding
      ? '非 ZIP 格式的密码固定按 UTF-8 处理，无需选择编码。'
      : '自研 AES 写入器，密码必须使用创建压缩包时使用的编码。';
    pwdEncHint.hidden = !!(archiveMode && pwdEnc && pwdEnc.disabled);
  }
  // 「同时存入密码库」在解压与压缩弹窗里都显示：只要勾选，点确定就按当前时间存一条，
  // 密码取本次弹窗里输入（或从密码库选择）的那一个，不再区分场景。
  const saveWrap = $('pwd-save-wrap');
  if (saveWrap) {
    saveWrap.hidden = false;
    $('pwd-save').checked = false;
  }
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
  if (next) askPassword(next.desc, next.onOk, next.path, next.mode);
  // 没有下一个弹窗时把焦点还给触发它的控件；队列里的下一个会自己记录触发点。
  else if (pwdTrigger && typeof pwdTrigger.focus === 'function') pwdTrigger.focus();
}
$('pwd-cancel').onclick = closePrompt;
$('pwd-input').onkeydown = (e) => { if (e.key === 'Enter') $('pwd-ok').click(); };
$('pwd-saved').onchange = () => {
  const v = $('pwd-saved').value;
  if (v) $('pwd-input').value = v;
};
$('pwd-ok').onclick = () => {
  const pwd = $('pwd-input').value;
  // 压缩场景允许留空（表示不加密）；解压场景必须输入密码。
  if (!pwd && !(pending && pending._mode === 'archive')) { toast('请输入密码'); return; }
  const encoding = $('pwd-encoding') ? $('pwd-encoding').value : '';
  const saveToVault = $('pwd-save-wrap') && !$('pwd-save-wrap').hidden && $('pwd-save').checked;
  const fn = pending;
  $('pwd-modal').hidden = true; pending = null;
  if (fn) fn(pwd, encoding, saveToVault);
  // 勾选「同时存入密码库」时在这里统一落库：备注用当前时间戳，
  // 密码就是本次弹窗里输入或选择的那一个，点完确定立刻能在密码库里看到。
  if (saveToVault && pwd) {
    // 按本次弹窗关联的路径入库，密码库自动解锁时才能优先匹配到对应的包；
    // 提示里不回显密码明文，避免被旁人从屏幕上看到。
    savePassword(pwd, vaultTimeLabel(), (fn && fn._path) || '').then((ok) => {
      if (ok) toast('已存入密码库');
    });
  }
  // fn 可能已同步打开新输入框（密码被拒），别用队列里的下一个覆盖它。
  const next = pendingQueue.shift();
  if (next && !pending) askPassword(next.desc, next.onOk, next.path, next.mode);
  else if (!pending && pwdTrigger && typeof pwdTrigger.focus === 'function') pwdTrigger.focus();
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
    const edit = document.createElement('button');
    edit.className = 'ghost icon'; edit.textContent = '✎'; edit.title = '修改';
    edit.onclick = () => openVaultEdit(v);
    const del = document.createElement('button');
    del.className = 'ghost icon'; del.textContent = '✕'; del.title = '删除';
    del.onclick = async () => {
      try { await api('/api/vault', 'POST', { action: 'delete', id: v.id }); await loadVault(); toast('已删除'); }
      catch (e) { toast('删除失败: ' + e.message); }
    };
    row.append(name, pw, path, eye, edit, del);
    box.appendChild(row);
  }
}
// 用当前时间生成密码库备注，像 2026-12-06 21:15:32，方便按保存时间分辨多条密码。
function vaultTimeLabel() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
    ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
}
async function savePassword(password, label, path) {
  try {
    await api('/api/vault', 'POST', { action: 'save', password, label, path });
    await loadVault();
    return true;
  } catch (e) { return false; }
}
// 修改密码库条目：弹出编辑框，保存成功后刷新列表。
let editingVaultId = null;
function openVaultEdit(v) {
  editingVaultId = v.id;
  $('vault-edit-pass').value = v.password || '';
  $('vault-edit-label').value = v.label || '';
  $('vault-edit-modal').hidden = false;
  $('vault-edit-pass').focus();
}
function closeVaultEdit() { $('vault-edit-modal').hidden = true; editingVaultId = null; }
$('vault-edit-cancel').onclick = closeVaultEdit;
$('vault-edit-save').onclick = async () => {
  const password = $('vault-edit-pass').value;
  if (!password) { toast('请输入密码'); return; }
  try {
    await api('/api/vault', 'POST', { action: 'update', id: editingVaultId,
      password, label: $('vault-edit-label').value.trim() });
    closeVaultEdit();
    await loadVault();
    toast('已修改');
  } catch (e) { toast('修改失败: ' + e.message); }
};
$('vault-edit-pass').onkeydown = (e) => { if (e.key === 'Enter') $('vault-edit-save').click(); };

$('btn-vault-add').onclick = async () => {
  const pw = $('vault-pass').value;
  if (!pw) { toast('请输入密码'); return; }
  if (await savePassword(pw, $('vault-label').value.trim(), '')) toast('已保存到密码库');
  $('vault-pass').value = ''; $('vault-label').value = '';
};

/* ---------- 配置 ---------- */
async function loadConfig() {
  try {
    cfg = await api('/api/config');
    setStatus(true);
    // 文件名编码与密码编码共用后端同一份代码页列表，选项与显示文字完全一致。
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
    const fmt = $('archive-fmt'); fmt.innerHTML = '';
    for (const f of cfg.formats) {
      const o = document.createElement('option'); o.value = f; o.textContent = f; fmt.appendChild(o);
    }
    $('archive-fmt').title = '仅解压：' + cfg.extractOnly.join(', ');
    // 初次进入压缩页就要按默认格式置灰，不能等到用户切换格式才生效。
    syncArchiveFormatOptions();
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

// 主动设置密码：记录到会话供随后的打开/解压使用，勾选时同时存入密码库。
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

/* ---------- 文件列表 ---------- */
async function doList(password) {
  const path = $('open-path').value.trim();
  if (!path) { toast('请先填写压缩包路径'); return; }
  try {
    listing = await api('/api/list', 'POST', {
      path, codepage: $('codepage').value,
      password: password || sessionPassword || '',
      passwordEncoding: sessionPasswordEncoding || '',
      // 没有主动设密码时让后端尝试密码库里的密码，避免用户还要手动去库里挑。
      useVault: !password && !sessionPassword
    });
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
  // 全选框跟着实际勾选状态走：部分选中时显示半选，不能只由 sel-all.onchange 单向驱动。
  const total = allTreePaths().length;
  const selAll = $('sel-all');
  if (selAll) {
    selAll.checked = total > 0 && selectedSet.size >= total;
    selAll.indeterminate = selectedSet.size > 0 && selectedSet.size < total;
  }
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
        // 打开应用时把历史任务静默登记为已提示，避免每次重开都重放通知；
        // 待密码任务的参数只存在内存里，重开后 jobParams 为空，弹框也重试不了，
        // 只有本次会话产生的任务（参数还在）才弹密码框。
        if (firstTaskSync) continue;
        if (j.needPassword && !j.ok && jobParams.has(j.id)) {
          // 按任务自己的 ID 取回参数，避免并行任务密码串台。
          const params = jobParams.get(j.id);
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
        } else if (j.needPassword && !j.ok) {
          // 无参数可重试的历史待密码任务：跳过，不弹框。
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
    passwordEncoding: sessionPasswordEncoding || '',
    // 列表阶段可能已用密码库自动解锁，解压时让后端复用同一份密码库。
    useVault: !sessionPassword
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
$('archive-fmt').onchange = () => { syncArchiveFormatOptions(); syncArchiveButton(); };
let archivePwd = '';
let archivePwdEnc = '';
// 格式能力以 /api/config 返回的 archiveCapabilities 为准；后端还没回来时按相同的规则兜底。
// 注意区分「能否设置密码」和「能否自定义密码编码」：
// 只有 7z 与 zip 能真正加密；其中只有 zip（自研 AES 写入器）支持自定义密码编码，
// 7z 的密码固定按 UTF-8 处理。
const ZIP_LIKE = ['zip','jar','whl','apk','epub','docx','xlsx','pptx','odt','ods','odp'];
const VOLUME_OK_FORMATS = ['7z','zip','tar.gz','tgz','tar.bz2','tbz2','tar.xz','txz','tar.zst','tzst','jar','whl','apk','epub','docx','xlsx','pptx','odt','ods','odp'];
function formatCapabilities(fmt) {
  if (cfg && cfg.archiveCapabilities && cfg.archiveCapabilities[fmt]) return cfg.archiveCapabilities[fmt];
  return {
    volume: VOLUME_OK_FORMATS.includes(fmt),
    archiveCodepage: ZIP_LIKE.includes(fmt),
    // 7-Zip 对 tar/gzip/bzip2/xz 的 -p 会静默忽略，只有 7z 和 zip 能真正加密。
    password: fmt === '7z' || fmt === 'zip',
    passwordEncoding: fmt === 'zip'
  };
}
function syncArchiveFormatOptions() {
  const fmt = $('archive-fmt') ? $('archive-fmt').value : '7z';
  const caps = formatCapabilities(fmt);
  const volume = $('volume'), cp = $('archive-codepage'), pwdBtn = $('btn-archive-pwd');
  const volumeWrap = $('volume-wrap'), cpWrap = $('archive-codepage-wrap');
  const pwdHint = $('archive-pwd-hint');
  volume.disabled = !caps.volume;
  volumeWrap.classList.toggle('is-muted', !caps.volume);
  volume.title = caps.volume ? '' : '该格式不支持分卷，请改用 7z 或 zip';
  cp.disabled = !caps.archiveCodepage;
  cpWrap.classList.toggle('is-muted', !caps.archiveCodepage);
  cp.title = caps.archiveCodepage ? '' : '非 UTF-8 文件名编码仅支持 ZIP';
  if (!caps.archiveCodepage) cp.value = '';
  // 只有真正支持加密的格式（7z / zip）才允许设置密码；
  // 其余格式即便传 -p 也只会产出明文，必须置灰并在清除已设密码，避免误以为已加密。
  pwdBtn.disabled = !caps.password;
  pwdBtn.classList.toggle('is-muted', !caps.password);
  pwdBtn.title = caps.password ? '设置压缩密码或选择密码库中的密码' : '当前格式不支持加密，请改用 7z 或 zip';
  if (!caps.password && archivePwd) {
    archivePwd = ''; archivePwdEnc = '';
    syncArchivePwdButton();
    toast('当前格式不支持加密，已清除密码设置');
  }
  // 密码弹窗里的编码选项只在 zip 下有意义：非 zip 格式锁定为自动，避免误设被忽略的编码。
  const pwdEnc = $('pwd-encoding'), pwdEncWrap = pwdEnc ? pwdEnc.parentElement : null;
  if (pwdEnc) {
    pwdEnc.disabled = !caps.passwordEncoding;
    if (!caps.passwordEncoding) pwdEnc.value = '';
    if (pwdEncWrap) pwdEncWrap.classList.toggle('is-muted', !caps.passwordEncoding);
    pwdEnc.title = caps.passwordEncoding ? '' : '非 ZIP 格式的密码固定按 UTF-8 处理，无需选择编码';
  }
  const pwdEncHint = $('pwd-encoding-hint');
  if (pwdEncHint) {
    pwdEncHint.textContent = caps.passwordEncoding
      ? '自研 AES 写入器，密码必须使用创建压缩包时使用的编码。'
      : (caps.password ? '非 ZIP 格式的密码固定按 UTF-8 处理，无需选择编码。'
                       : '当前格式不支持加密，请改用 7z 或 zip。');
    pwdEncHint.hidden = caps.passwordEncoding;
  }
  if (pwdHint) pwdHint.classList.toggle('is-muted', !caps.password);
  const tip = $('file-fmt-tip');
  if (tip) {
    tip.textContent = caps.volume ? '' : (fmt === 'tar' ? 'tar 格式本身无法分卷' : '该格式不支持分卷');
    tip.hidden = caps.volume;
  }
  const wrap = $('src-chips');
  if (wrap) for (const chip of wrap.querySelectorAll('.chip')) {
    chip.classList.toggle('cant-volume', !caps.volume);
    chip.title = caps.volume ? (chip.dataset.path || '') : '该格式不支持分卷';
  }
  // 非 zip 格式会忽略自定义密码编码，清空已选值，避免提交一个暗地里不生效的编码。
  if (!caps.passwordEncoding && archivePwdEnc) {
    archivePwdEnc = '';
    toast('当前格式不支持自定义密码编码，已重置为自动');
  }
  // 不支持加密的格式连密码一起清掉（上一个分支可能已清过编码，这里避免重复提示）。
  if (!caps.password) archivePwdEnc = '';
}
function syncArchivePwdButton() {
  const btn = $('btn-archive-pwd');
  btn.textContent = archivePwd ? '已设置（点此修改）' : '设置密码…';
  btn.classList.toggle('is-set', !!archivePwd);
}
$('btn-archive-pwd').onclick = () => {
  // 压缩密码也走解压那一套弹窗：密码库选择、编码、存入密码库都在同一处。
  askPassword('设置压缩密码；留空则不加密。', (pwd, encoding) => {
    archivePwd = pwd || '';
    // 非 zip 格式的密码编码固定按 UTF-8 处理，不保留用户误选的编码。
    archivePwdEnc = formatCapabilities($('archive-fmt').value).passwordEncoding ? (encoding || '') : '';
    syncArchivePwdButton();
  }, $('archive-out').value.trim() || defaultOut(), 'archive');
};
$('btn-archive').onclick = async () => {
  const out = $('archive-out').value.trim();
  const typed = $('src-path').value.split(',').map(s => s.trim()).filter(Boolean);
  const allSources = [...new Set([...sources, ...typed])];
  if (!allSources.length) { toast('请先添加要压缩的文件或文件夹'); return; }
  runJob('/api/archive', {
    sources: allSources, output: out || defaultOut(), fmt: $('archive-fmt').value,
    level: Number($('level').value), threads: Number($('ar-threads').value),
    volume: $('volume').value,
    password: formatCapabilities($('archive-fmt').value).password ? (archivePwd || null) : null,
    passwordEncoding: formatCapabilities($('archive-fmt').value).passwordEncoding ? (archivePwdEnc || '') : '',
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
async function pickInto(target, directory, multiple) {
  let picked;
  try {
    // 压缩源一次挑多个路径；其余场景仍是单选。
    picked = await app.pickFile({ multiple: !!multiple, directory: !!directory });
  } catch (e) {
    // 选择器本身没打开（而非用户取消）：调用方会退回内置路径浏览器。
    toast('打开选择器失败，请手动输入路径');
    return null;
  }
  if (picked && picked.length) {
    target.value = [...new Set(picked)].join(', ');
    // 选压缩源时和手工输入一样刷新来源列表与大小统计，否则 chips 不显示。
    const isSource = !!(target.id === 'src-path' || target.closest('#source-input'));
    if (isSource) {
      sources = [...new Set([...sources, ...picked])];
      target.value = '';
      renderSources();
      loadSourceStats();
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
let browseMulti = false;
let browseSelection = new Set();
function refreshBrowseRows() {
  // 只更新每行方框的勾选状态，避免重新拉取目录导致滚动位置丢失。
  for (const b of document.querySelectorAll('#browse-list .browse-item')) {
    const path = b.dataset.browsePath;
    if (!path) continue;
    const on = browseSelection.has(path);
    if (on === b.classList.contains('selected')) continue;
    b.classList.toggle('selected', on);
    const mark = b.querySelector('.browse-check');
    if (mark) mark.textContent = on ? '☑' : '☐';
    else if (b.classList.contains('browse-file')) {
      b.textContent = (on ? '☑ ' : '☐ ') + b.dataset.browseName;
    }
  }
}
function renderBrowseRoots() {
  const box = $('browse-quick');
  const list = $('browse-quick-list');
  if (!box || !list) return;
  const roots = (cfg && cfg.browseRoots) || [];
  list.innerHTML = '';
  if (!roots.length) { box.hidden = true; return; }
  box.hidden = false;
  for (const root of roots) {
    const b = document.createElement('button');
    b.className = 'browse-root'; b.type = 'button';
    b.textContent = root.label || root.path;
    b.title = root.path;
    // 点快捷位置直接进入该目录；不改变已勾选的文件。
    b.onclick = () => renderBrowser(root.path);
    list.appendChild(b);
  }
}
async function openBrowser(target, startPath, multi) {
  browseTarget = target;
  browseMulti = !!multi;
  browseSelection = new Set(
    browseMulti ? target.value.split(',').map(s => s.trim()).filter(Boolean) : []
  );
  $('browse-hint').hidden = !browseMulti;
  $('browse-current-folder').hidden = !browseMulti;
  $('browse-ok').textContent = browseMulti ? '确定' : '选择此路径';
  // 起点取第一段路径的父目录；多段路径不要整串按 / 切开，否则只剩最后一段。
  const first = target.value.split(',')[0].trim();
  browsePath = (startPath || first.split('/').slice(0, -1).join('/') || (cfg && cfg.home) || '');
  renderBrowseRoots();
  $('browse-modal').hidden = false;
  await renderBrowser(browsePath);
}
async function renderBrowser(path) {
  $('browse-list').textContent = '加载中…';
  try {
    const r = await api('/api/browse', 'POST', { path: path || '' });
    browsePath = r.path;
    $('browse-path').value = r.path;
    $('btn-browse-current-folder').textContent =
      '选择当前文件夹：' + (r.path.split('/').pop() || r.path);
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
      empty.textContent = '此目录下没有可访问的文件或文件夹'; list.appendChild(empty);
    }
    for (const e of r.entries) {
      const b = document.createElement('button');
      b.className = 'browse-item'; b.type = 'button';
      b.dataset.browsePath = e.path;
      b.dataset.browseName = e.name;
      if (e.dir) {
        // 多选时文件夹既能进入继续挑文件，也能把自己整包选上。
        const chosen = browseMulti && browseSelection.has(e.path);
        b.classList.add('browse-folder');
        if (chosen) b.classList.add('selected');
        b.innerHTML = '';
        if (browseMulti) {
          // 左侧方框专门负责勾选，点名称才进入；手机上也能直接点方框。
          const mark = document.createElement('span');
          mark.className = 'browse-check';
          mark.textContent = chosen ? '☑' : '☐';
          mark.onclick = (ev) => {
            ev.stopPropagation();
            if (browseSelection.has(e.path)) browseSelection.delete(e.path);
            else browseSelection.add(e.path);
            // 勾选后不立刻写回地址框，等点「确定」再统一提交。
            refreshBrowseRows();
          };
          b.appendChild(mark);
          b.appendChild(document.createTextNode(' 📁 ' + e.name));
        } else {
          b.textContent = '📁 ' + e.name;
        }
        b.onclick = () => renderBrowser(e.path);
      } else {
        const chosen = browseSelection.has(e.path);
        b.classList.add('browse-file');
        if (chosen) b.classList.add('selected');
        b.textContent = (chosen ? '☑ ' : '☐ ') + e.name;
        b.onclick = () => {
          if (browseSelection.has(e.path)) browseSelection.delete(e.path);
          else browseSelection.add(e.path);
          refreshBrowseRows();
        };
      }
      list.appendChild(b);
    }
  } catch (err) {
    $('browse-list').innerHTML = '';
    const p = document.createElement('p'); p.className = 'empty'; p.textContent = err.message;
    $('browse-list').appendChild(p);
  }
}
$('btn-browse-current-folder').onclick = () => {
  // 多选压缩源时，一键把当前目录整体加入/移出选择。
  if (!browseTarget || !browseMulti || !browsePath) return;
  if (browseSelection.has(browsePath)) browseSelection.delete(browsePath);
  else browseSelection.add(browsePath);
  refreshBrowseRows();
};
$('browse-cancel').onclick = () => { $('browse-modal').hidden = true; browseTarget = null; browseSelection.clear(); };
$('browse-ok').onclick = () => {
  const typed = $('browse-path').value.trim();
  if (browseMulti) {
    // 输入框默认显示当前目录，只有用户改动过才把手输路径一并带上。
    if (typed && typed !== browsePath) {
      for (const p of typed.split(',').map(s => s.trim()).filter(Boolean)) {
        browseSelection.add(p);
      }
    }
    if (browseTarget) browseTarget.value = [...browseSelection].join(', ');
  } else if (browseTarget) {
    browseTarget.value = typed || browsePath;
  }
  if (browseTarget === $('src-path')) renderSources();
  $('browse-modal').hidden = true; browseTarget = null; browseSelection.clear();
};
// 有原生选择器时优先使用；仅在选择器打不开时回退内置浏览器，手机上也能选。
for (const [btnId, target, isDir, multi] of [
  ['btn-pick', $('open-path'), false, false],
  ['btn-pick-src', $('src-path'), false, true],
  ['btn-pick-dest', $('extract-dest'), true, false],
  ['btn-pick-out', $('archive-out'), true, false],
]) {
  const btn = $(btnId);
  if (!btn) continue;
  if (typeof app.pickFile === 'function') {
    btn.onclick = () => pickInto(target, isDir, multi).then(p => {
      // 只有原生选择器没打开时才退回内置浏览器；用户手动关闭就不再弹框。
      if (p === null) openBrowser(target, target.value, multi);
    });
  } else {
    btn.onclick = () => openBrowser(target, target.value, multi);
  }
}

/* ---------- 键盘与遮罩关闭 ---------- */
// Esc 关闭最上层弹窗，密码框沿用 closePrompt（会接着处理排队请求）。
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  if (!$('browse-modal').hidden) { $('browse-cancel').click(); return; }
  if (!$('alert-modal').hidden) { $('alert-ok').click(); return; }
  if (!$('pwd-modal').hidden) { closePrompt(); return; }
  if (!$('vault-edit-modal').hidden) { closeVaultEdit(); }
});
// 路径框回车直接打开。
$('open-path').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') { e.preventDefault(); doList(); }
});
// 点遮罩关闭；密码框不参与，取消要连带处理排队请求。
for (const id of ['alert-modal', 'browse-modal', 'vault-edit-modal']) {
  $(id).addEventListener('mousedown', (e) => {
    if (e.target !== $(id)) return;
    if (id === 'alert-modal') $('alert-ok').click();
    else if (id === 'vault-edit-modal') closeVaultEdit();
    else $('browse-cancel').click();
  });
}

// 页面标题跟随系统语言（窗口边框由 fnOS 用 i18n 名称显示，这里仅兜住浏览器标题）。
try {
  const lang = (navigator.language || '').toLowerCase();
  if (!lang.startsWith('zh')) document.title = 'YuZip';
} catch (e) { /* 取不到语言时保留默认标题 */ }

loadConfig();
initFromUrl();
renderSources();
