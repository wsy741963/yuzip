import { TrimApp } from './vendor/trimjs.js';

const app = new TrimApp();
const $ = (id) => document.getElementById(id);
let cfg = null;
let listing = null;
let jobId = null;
let pollTimer = null;
let sources = [];
let vault = [];
// 刚刚打开当前压缩包所用的密码，解压时复用该密码，
// 避免就同一个压缩包向用户重复询问。
let sessionPassword = '';
// 排队的密码输入框。多个操作可能同时要求输入密码
// （例如一次列表请求加上一个已完成的任务）；若只用一个全局槽位，
// 就会让其中一个悄悄覆盖另一个，从而执行错误的回调。
// 每个条目还携带需要记住密码的路径，
// 这样「记住密码」保存的才是真正需要密码的那个压缩包。
let pendingQueue = [];
let pending = null;
// 每个任务按自身 ID 保存启动参数，密码重试时取回对应任务的参数，
// 而不是共享「最后启动的任务」——后者在并行任务下会导致密码串台。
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
    // /api/list 返回 401 表示「需要密码」，并非硬性失败。
    err.needPassword = !!(data && data.needPassword);
    throw err;
  }
  return data || {};
}

/* ---------- 标签页 ---------- */
let activeTab = '';
function showTab(name) {
  activeTab = name;
  for (const t of document.querySelectorAll('.tab')) t.classList.toggle('active', t.dataset.tab === name);
  for (const p of document.querySelectorAll('.panel')) p.hidden = (p.id !== 'panel-' + name);
  if (name === 'vault') loadVault();
  if (name === 'tasks') startMonitor();
}
for (const t of document.querySelectorAll('.tab')) t.onclick = () => showTab(t.dataset.tab);

/* ---------- 状态 / 提示 ---------- */
function setStatus(ok, text) {
  $('status-dot').className = 'dot ' + (ok ? 'online' : 'offline');
  $('status-text').textContent = text;
}
// 每 3 秒做一次轻量级服务检查。只更新圆点/文字，不碰
// 配置/密码库界面，因此无论当前在哪个标签页都可安全运行。
async function checkStatus() {
  if (document.hidden) return;   // 页面处于后台时无需显示任何内容
  try {
    await api('/api/ping');
    if ($('status-dot').classList.contains('offline')) setStatus(true, '运行中');
  } catch (e) {
    setStatus(false, '连接失败: ' + e.message);
  }
}
// iframe 销毁时释放定时器，让已分离的视图停止轮询。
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

// 将文本复制到剪贴板。应用运行在 iframe 中，异步
// Clipboard API 常被禁用；此时回退到临时的 textarea + execCommand。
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
function askPassword(desc, onOk, path) {
  // 若已有输入框打开，就排队等待，而不是替换它。
  if (pending) { pendingQueue.push({ desc, onOk, path }); return; }
  pending = onOk;
  pending._path = path || '';
  $('pwd-desc').textContent = desc || '该压缩包已加密，请输入解压密码。';
  $('pwd-input').value = '';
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
$('pwd-ok').onclick = async () => {
  const pwd = $('pwd-input').value;
  if (!pwd) { toast('请输入密码'); return; }
  const remember = $('pwd-remember').checked;
  const fn = pending;
  const savePath = (fn && fn._path) || $('open-path').value.trim();
  $('pwd-modal').hidden = true; pending = null;
  if (remember) await savePassword(pwd, '', savePath);
  if (fn) fn(pwd);
  // fn 可能已同步打开一个新的输入框（例如密码被拒绝）；
  // 不要用队列里的下一个把它覆盖掉。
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
    box.innerHTML = '<p class="muted empty">还没有保存的密码。解压加密包时勾选「记住密码」即可自动保存。</p>';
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
    // 只显示压缩包名称；完整路径放在提示信息里，这样长路径
    // 仍然可读，不会把开头的 "/" 挤到末尾。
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
    setStatus(true, '运行中');
    // 解压和压缩的代码页菜单都来自同一份后端列表，
    // 因此两个面板中的选项及其标签保持一致。
    const buildCodepages = (sel) => {
      sel.innerHTML = '';
      for (const c of cfg.codepages) {
        const o = document.createElement('option'); o.value = c.value; o.textContent = c.label; sel.appendChild(o);
      }
    };
    buildCodepages($('codepage'));
    buildCodepages($('archive-codepage'));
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

/* ---------- 文件列表 ---------- */
async function doList(password) {
  const path = $('open-path').value.trim();
  if (!path) { toast('请先填写压缩包路径'); return; }
  // 在确实使用过密码之前，隐藏「记住密码」选项。
  $('save-pwd-row').hidden = true;
  $('save-pwd').checked = false;
  try {
    listing = await api('/api/list', 'POST', {
      path, codepage: $('codepage').value, password: password || ''
    });
    // 保留有效的密码（手动输入或来自密码库），
    // 供随后的解压步骤使用。
    sessionPassword = password || listing.usedPassword || '';
    // 「记住密码」只在确实使用密码打开过压缩包后才出现——
    // 在弹出过密码输入框之前完全隐藏它。
    $('save-pwd-row').hidden = !sessionPassword;
    if (!sessionPassword) $('save-pwd').checked = false;
    renderListing();
    if (listing.autoUnlocked) toast('已用密码库中的密码打开');
  } catch (e) {
    if (e.needPassword) {
      askPassword(e.message, (pwd) => doList(pwd), path);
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

// 根据扁平的成员列表构建文件夹树。压缩包条目可能省略
// 显式的文件夹行，因此中间文件夹需从路径各部分推断出来。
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
function treeCheckedState(node) {
  if (!node.children.size) return listing.selected.includes(node.path) ? 'checked' : 'unchecked';
  const paths = treePaths(node, []);
  const n = paths.filter(p => listing.selected.includes(p)).length;
  return n === 0 ? 'unchecked' : (n === paths.length ? 'checked' : 'partial');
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
function renderTreeNode(node, container, depth) {
  const row = document.createElement('div');
  row.className = 'file-row tree-row';
  row.style.paddingLeft = (6 + depth * 16) + 'px';
  const sel = document.createElement('input'); sel.type = 'checkbox';
  const st = treeCheckedState(node);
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
  name.onclick = () => { sel.checked = !sel.checked; sel.onchange(); };
  row.appendChild(name);
  const sz = document.createElement('span'); sz.className = 'file-size muted';
  sz.textContent = humanSize(nodeSize(node));
  row.appendChild(sz);
  container.appendChild(row);
  if (node.children.size && node._expanded) {
    const kids = [...node.children.values()];
    kids.sort((a, b) => (b.folder - a.folder) || a.name.localeCompare(b.name));
    for (const c of kids) renderTreeNode(c, container, depth + 1);
  }
}
function renderTree() {
  const fl = $('filelist'); const top = fl.scrollTop;
  fl.innerHTML = '';
  const kids = [...treeRoot.children.values()];
  kids.sort((a, b) => (b.folder - a.folder) || a.name.localeCompare(b.name));
  for (const c of kids) renderTreeNode(c, fl, 0);
  fl.scrollTop = top;
  $('btn-extract').disabled = !listing || !listing.entries || !listing.entries.length;
  updateSelCount();
}

function renderListing() {
  listing.selected = listing.selected || [];
  $('list-card').hidden = false;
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

// 只要有可压缩的内容就启用「开始压缩」：添加了来源标签，
// 或在来源输入框中键入了路径（点击时添加）。
function syncArchiveButton() {
  const ready = sources.length > 0 || !!($('src-path').value || '').trim();
  $('btn-archive').disabled = !ready;
}

function currentDir() {
  // 新压缩包默认存放位置：第一个来源所在的文件夹，或
  // （在添加来源之前选择目标时）后端报告的用户主目录，
  // 若都没有则回退到第一个存储卷。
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

function describe(j) {
  const r = j.result || {};
  if (j.cancelled) return '已停止';
  if (j.done && !j.ok) return '失败: ' + (j.error || '未知错误');
  if (r.dest) {
    const enc = r.filenameEncoding ? `，文件名按 ${r.filenameEncoding.toUpperCase()} 还原` : '';
    return `已解压 ${r.files != null ? r.files + ' 个文件' : '内容'}到 ${r.dest}${enc}`;
  }
  if (r.output) {
    const parts = [`已生成 ${r.output}`];
    if (r.volumes) parts.push(`共 ${r.volumes} 个分卷`);
    return parts.join('，');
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
  // 复制该任务的完整输出，便于反馈问题。点击时按需从服务端取全量日志，
  // 因此控制台折叠或轮询只回传末尾片段时也能拿到完整内容。
  const copy = document.createElement('button');
  copy.className = 'ghost'; copy.type = 'button';
  copy.textContent = '复制输出';
  copy.onclick = async () => {
    // 列表里的 j.log 只有末尾 60 行；点复制时从服务端取完整日志，
    // 与按钮“复制完整输出”的语义一致。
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

  // 每个任务独立的控制台：各任务保留自己的实时日志，因此多个任务
  // 可同时运行，你可展开任意一个想查看的任务。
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
    // 显示排队状态 + 并行上限。
    const qi = $('queue-info');
    if (qi) qi.textContent = r.max ? `· 并行上限 ${r.max}${r.queued ? ' · 排队 ' + r.queued : ''}` : '';
    const pl = $('parallel-limit');
    if (pl && r.max && Number(pl.value) !== r.max) pl.value = r.max;
    const list = $('task-list');
    // 列表每秒重建一次。重新创建 <pre> 会把 scrollTop 重置为 0，
    // 使正在阅读长日志的用户被拽回顶部，
    // 从而无法向下滚动。记住每个控制台的展开状态与滚动位置，
    // 随后在下方恢复。同时记录用户是否在跟随日志末尾：
    // 运行中的任务继续自动滚动，
    // 而回看历史的用户则保持原来的精确位置。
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
        // 必须在插入后设置，这样布局（scrollHeight）才可用。
        pre.scrollTop = s.follow ? pre.scrollHeight : s.top;
      }
    }

    // 对自上次检查以来已完成的任务，只通知一次。
    for (const j of jobs) {
      if (j.done && !seenJobs.has(j.id)) {
        seenJobs.add(j.id);
        if (j.needPassword && !j.ok) {
          // 按任务自己的 ID 取回启动参数，避免并行任务之间密码串台——
          // 全局「最后启动的任务」参数会被其它等待密码的任务误用。
          const params = jobParams.get(j.id) || {};
          const payload = params.payload;
          const taskPath = (payload && (payload.path || (payload.sources || [])[0])) || '';
          askPassword(j.error, (pwd) => {
            if (params.endpoint && payload) {
              startJob(params.endpoint, Object.assign({}, payload, { password: pwd }), params.title);
            }
          }, taskPath);
        } else {
          toast(j.ok ? '任务完成: ' + (j.title || j.kind) : (j.cancelled ? '任务已停止' : '任务失败: ' + (j.error || '')));
        }
      }
    }
  } catch (e) { /* 监控并非关键功能 */ }
}

function anyActiveJobs(jobs) {
  return (jobs || []).some(j => !j.done);
}
function stopMonitor() {
  if (monitorTimer) { clearInterval(monitorTimer); monitorTimer = null; }
}
// 在任务面板打开或仍有任务运行时轮询（这样在其他标签页也能
// 收到完成提示）。当一切空闲且用户已离开任务面板后停止——
// 不保留永不停止的 1 秒定时器。
async function monitorTick() {
  if (document.hidden) return;              // 标签页在后台：跳过本次轮询
  try {
    const r = await api('/api/jobs');
    await refreshTasks();
    if (activeTab !== 'tasks' && !anyActiveJobs(r.jobs)) stopMonitor();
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
      askPassword(e.message, (pwd) => startJob(endpoint, Object.assign({}, payload, { password: pwd }), title),
        payload.path || (payload.sources || [])[0] || '');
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
$('btn-list').onclick = () => { sessionPassword = ''; doList(); };
$('codepage').onchange = () => { if ($('open-path').value.trim()) doList(sessionPassword); };

$('btn-extract').onclick = async () => {
  const path = $('open-path').value.trim();
  if (!path) { toast('请先打开一个压缩包'); return; }
  const members = (listing && listing.selected && listing.selected.length) ? listing.selected : null;
  const payload = {
    path, dest: $('extract-dest').value.trim() || null,
    codepage: $('codepage').value, overwrite: $('overwrite').checked,
    threads: Number($('ex-threads').value), members,
    password: sessionPassword || ''
  };
  if ($('save-pwd').checked && sessionPassword) {
    await savePassword(sessionPassword, path.split('/').pop(), path);
  }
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
  // 已键入但未显式添加的来源也算在内。
  const typed = $('src-path').value.split(',').map(s => s.trim()).filter(Boolean);
  const allSources = [...new Set([...sources, ...typed])];
  if (!allSources.length) { toast('请先添加要压缩的文件或文件夹'); return; }
  if (pwd && $('save-archive-pwd').checked) await savePassword(pwd, '压缩包密码', out || defaultOut());
  runJob('/api/archive', {
    sources: allSources, output: out || defaultOut(), fmt: $('archive-fmt').value,
    level: Number($('level').value), threads: Number($('ar-threads').value),
    volume: $('volume').value, password: pwd,
    utf8: $('archive-codepage').value === 'utf-8',
    archiveCodepage: $('archive-codepage').value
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
function renderTaskList() { jobId = null; refreshTasks(); }

/* ---------- fnOS 文件选择器 ---------- */
async function pickInto(target, directory, append) {
  try {
    const picked = await app.pickFile({ multiple: false, directory: !!directory });
    if (picked && picked.length) {
      if (append) {
        const vals = target.value.split(',').map(s => s.trim()).filter(Boolean);
        target.value = [...new Set([...vals, picked[0]])].join(', ');
      } else {
        target.value = picked[0];
      }
    }
    return picked && picked[0];
  } catch (e) {
    toast('打开选择器失败，请手动输入路径');
    return '';
  }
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
// 文件夹选择器：有原生 fnOS 选择器时优先使用，但始终显示
// 应用内浏览器按钮，让手机用户也有可用的路径选择方式。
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
      if (!p) openBrowser(target, target.value);
    });
  } else {
    btn.onclick = () => openBrowser(target, target.value);
  }
}

loadConfig();
initFromUrl();
renderSources();
