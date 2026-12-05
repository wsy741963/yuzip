import { TrimApp } from './vendor/trimjs.js';

const app = new TrimApp();
const $ = (id) => document.getElementById(id);
let cfg = null;
let listing = null;
let jobId = null;
let pollTimer = null;
let sources = [];
let vault = [];
// Password that just opened the current archive, reused for extraction so the
// user is not asked twice for the same archive.
let sessionPassword = '';
// Remembers what the pending action was while a password prompt is open, so the
// same click resumes once a password is supplied.
let pending = null;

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
    // 401 from /api/list means "needs a password", not a hard failure.
    err.needPassword = !!(data && data.needPassword);
    throw err;
  }
  return data || {};
}

/* ---------- tabs ---------- */
function showTab(name) {
  for (const t of document.querySelectorAll('.tab')) t.classList.toggle('active', t.dataset.tab === name);
  for (const p of document.querySelectorAll('.panel')) p.hidden = (p.id !== 'panel-' + name);
  if (name === 'vault') loadVault();
  if (name === 'tasks') startMonitor();
}
for (const t of document.querySelectorAll('.tab')) t.onclick = () => showTab(t.dataset.tab);

/* ---------- status / toast ---------- */
function setStatus(ok, text) {
  $('status-dot').className = 'dot ' + (ok ? 'online' : 'offline');
  $('status-text').textContent = text;
}
let toastTimer = null;
function toast(msg) {
  const el = $('toast');
  el.textContent = msg; el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 4200);
}

/* ---------- password prompt ---------- */
function askPassword(desc, onOk) {
  pending = onOk;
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
function closePrompt() { $('pwd-modal').hidden = true; pending = null; }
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
  $('pwd-modal').hidden = true; pending = null;
  if (remember) await savePassword(pwd, '', $('open-path').value.trim());
  if (fn) fn(pwd);
};

/* ---------- vault ---------- */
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
    // Show just the archive name; the full path is in the tooltip so long
    // paths stay readable without the leading "/" being pushed to the end.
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
  } catch (e) { /* non-fatal: the operation already succeeded */ }
}
$('btn-vault-add').onclick = async () => {
  const pw = $('vault-pass').value;
  if (!pw) { toast('请输入密码'); return; }
  await savePassword(pw, $('vault-label').value.trim(), '');
  $('vault-pass').value = ''; $('vault-label').value = '';
  toast('已保存到密码库');
};

/* ---------- config ---------- */
async function loadConfig() {
  try {
    cfg = await api('/api/config');
    setStatus(true, '运行中');
    const cp = $('codepage');
    cp.innerHTML = '';
    for (const c of cfg.codepages) {
      const o = document.createElement('option'); o.value = c.value; o.textContent = c.label; cp.appendChild(o);
    }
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

/* ---------- listing ---------- */
async function doList(password) {
  const path = $('open-path').value.trim();
  if (!path) { toast('请先填写压缩包路径'); return; }
  try {
    listing = await api('/api/list', 'POST', {
      path, codepage: $('codepage').value, password: password || ''
    });
    // Keep whatever password worked (typed or from the vault) for the extract
    // step that follows.
    sessionPassword = password || listing.usedPassword || '';
    renderListing();
    if (listing.autoUnlocked) toast('已用密码库中的密码打开');
  } catch (e) {
    if (e.needPassword) {
      askPassword(e.message, (pwd) => doList(pwd));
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

function renderListing() {
  listing.selected = listing.selected || [];
  $('list-card').hidden = false;
  $('list-summary').textContent = `${listing.count} 项${listing.zip ? ' · ZIP' : ''}`;
  const fl = $('filelist'); fl.innerHTML = '';
  for (const e of listing.entries) {
    const key = e.Path || '';
    const row = document.createElement('label'); row.className = 'file-row';
    const sel = document.createElement('input'); sel.type = 'checkbox';
    sel.checked = listing.selected.includes(key);
    sel.onchange = () => {
      if (sel.checked) { if (!listing.selected.includes(key)) listing.selected.push(key); }
      else { listing.selected = listing.selected.filter(x => x !== key); }
      updateSelCount();
    };
    const name = document.createElement('span');
    name.className = 'file-name';
    name.textContent = ($('codepage').value && e.FixedPath) ? e.FixedPath : key;
    if (e.Garbled) name.classList.add('bad');
    if (e.Folder) name.classList.add('folder');
    const sz = document.createElement('span'); sz.className = 'file-size muted';
    sz.textContent = e.Folder ? '' : humanSize(e.Size);
    row.append(sel, name, sz); fl.appendChild(row);
    sel._key = key;
  }
  $('btn-extract').disabled = false;
  updateSelCount();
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
  if (!listing) return;
  const keys = listing.entries.map(e => e.Path || '');
  listing.selected = $('sel-all').checked ? keys : [];
  for (const cb of document.querySelectorAll('#filelist input[type=checkbox]')) cb.checked = $('sel-all').checked;
  updateSelCount();
};

/* ---------- sources ---------- */
function renderSources() {
  const c = $('src-chips'); c.innerHTML = '';
  sources.forEach((s, i) => {
    const chip = document.createElement('span'); chip.className = 'chip';
    chip.textContent = s;
    const x = document.createElement('span'); x.textContent = '×';
    x.onclick = () => { sources.splice(i, 1); renderSources(); };
    chip.appendChild(x); c.appendChild(chip);
  });
  $('btn-archive').disabled = sources.length === 0;
  $('archive-out').placeholder = defaultOut();
}

function currentDir() {
  // Where a new archive should go by default: the first source's folder, or
  // (when picking a destination before adding sources) the user's home folder
  // reported by the backend, falling back to the first volume.
  const first = sources[0] || '';
  if (first && first.includes('/')) return first.substring(0, first.lastIndexOf('/'));
  return (cfg && cfg.home) || '/vol1/1000';
}

function defaultOut() {
  const first = sources[0] || '';
  const base = first.split('/').pop().replace(/\.[^.]+$/, '') || 'archive';
  return currentDir() + '/' + base + '.' + $('archive-fmt').value;
}

/* ---------- jobs ---------- */
const seenJobs = new Set();   // jobs already reported as finished (for toast/badge)
let monitorTimer = null;      // polls the task list while the panel is open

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

function taskRow(j) {
  const st = jobStatus(j);
  const row = document.createElement('div');
  row.className = 'task-row ' + st.cls;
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

  row.append(head, bar, meta, detail, actions);
  return row;
}

async function refreshTasks() {
  try {
    const r = await api('/api/jobs');
    const jobs = r.jobs || [];
    const running = jobs.filter(j => !j.done).length;
    const badge = $('task-badge');
    badge.hidden = running === 0;
    badge.textContent = running;
    $('tasks-empty').hidden = jobs.length > 0;
    const list = $('task-list');
    list.innerHTML = '';
    for (const j of jobs) list.appendChild(taskRow(j));

    // Compact inline card: always visible on every tab, shows the newest task.
    // Lets the user watch/stop the current job without leaving their work tab.
    const latest = jobs[0];
    const inline = $('task-card');
    if (latest) {
      inline.hidden = false;
      $('task-title').textContent = latest.title || latest.kind;
      $('task-result').textContent = describe(latest);
      $('progress-bar').style.width = (latest.progress || 0) + '%';
      const st = jobStatus(latest);
      $('task-log').textContent = st.text + ' · ' + Math.round(latest.progress || 0) + '%' +
        (latest.started ? ' · 用时 ' + fmtElapsed(latest.elapsed) : '');
      const cancelBtn = $('btn-cancel');
      cancelBtn.hidden = latest.done;
      cancelBtn.dataset.id = latest.id;
    } else {
      inline.hidden = true;
    }

    // Notify once for jobs that finished since we last looked.
    for (const j of jobs) {
      if (j.done && !seenJobs.has(j.id)) {
        seenJobs.add(j.id);
        if (j.needPassword && !j.ok) {
          const payload = lastPayload;
          askPassword(j.error, (pwd) => {
            if (payload) startJob(lastEndpoint, Object.assign({}, payload, { password: pwd }), lastTitle);
          });
        } else {
          toast(j.ok ? '任务完成: ' + (j.title || j.kind) : (j.cancelled ? '任务已停止' : '任务失败: ' + (j.error || '')));
        }
      }
    }
  } catch (e) { /* monitor is non-critical */ }
}

function startMonitor() {
  if (monitorTimer) return;
  refreshTasks();
  monitorTimer = setInterval(refreshTasks, 1000);
}

async function startJob(endpoint, payload, title) {
  try {
    const r = await api(endpoint, 'POST', Object.assign({}, payload, { title }));
    jobId = r.id;
    startMonitor();
    refreshTasks();
  } catch (e) {
    if (e.needPassword) {
      askPassword(e.message, (pwd) => startJob(endpoint, Object.assign({}, payload, { password: pwd }), title));
      return;
    }
    toast('启动失败: ' + e.message);
  }
}

let lastPayload = null, lastEndpoint = null, lastTitle = '';
function runJob(endpoint, payload, title) {
  lastPayload = payload; lastEndpoint = endpoint; lastTitle = title;
  startJob(endpoint, payload, title);
}

/* ---------- wiring ---------- */
$('btn-refresh').onclick = loadConfig;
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

$('btn-add-src').onclick = () => {
  const vals = $('src-path').value.split(',').map(s => s.trim()).filter(Boolean);
  sources = [...new Set([...sources, ...vals])];
  $('src-path').value = ''; renderSources();
};
$('archive-fmt').onchange = () => { if (!$('archive-out').value) $('archive-out').placeholder = defaultOut(); };
// Prefill the output placeholder with the default (source) directory so the
// "where will it be saved" answer is always visible.
$('archive-out').placeholder = defaultOut();
$('btn-archive').onclick = async () => {
  const pwd = $('archive-password').value || null;
  if (pwd && $('save-archive-pwd').checked) await savePassword(pwd, '压缩包密码', $('archive-out').value.trim() || defaultOut());
  runJob('/api/archive', {
    sources, output: $('archive-out').value.trim() || defaultOut(), fmt: $('archive-fmt').value,
    level: Number($('level').value), threads: Number($('ar-threads').value),
    volume: $('volume').value, password: pwd,
    utf8: $('archive-codepage').value === 'utf-8',
    archiveCodepage: $('archive-codepage').value
  }, '压缩 ' + sources.length + ' 项');
};
$('btn-cancel').onclick = async () => {
  const id = $('btn-cancel').dataset.id || jobId;
  if (!id) return;
  try { await api('/api/cancel', 'POST', { id }); toast('已请求停止'); refreshTasks(); }
  catch (e) { toast('停止失败: ' + e.message); }
};
$('btn-clear-tasks').onclick = async () => {
  try { await api('/api/jobs/clear', 'POST', {}); renderTaskList(); toast('已清除'); }
  catch (e) { toast('清除失败: ' + e.message); }
};
function renderTaskList() { jobId = null; refreshTasks(); }

/* ---------- fnOS file picker ---------- */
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
if (typeof app.pickFile === 'function') {
  $('btn-pick').hidden = false;
  $('btn-pick-src').hidden = false;
  $('btn-pick-dest').hidden = false;
  $('btn-pick').onclick = async () => { await pickInto($('open-path'), false, false); };
  $('btn-pick-src').onclick = () => pickInto($('src-path'), true, true);
  $('btn-pick-dest').onclick = () => pickInto($('extract-dest'), true, false);
}

/* ---------- in-app path browser ----------
   A built-in fallback that works everywhere (phone app included), for both
   files and directories: type a path, tap a folder to descend, tap 选择 to use
   the current path. The native fnOS picker is used above when available. */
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
// Folder pickers: prefer the native fnOS picker when present, but ALWAYS show
// the in-app browser button so phone users have a working path selector too.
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
$('archive-out').oninput = () => { if (!$('archive-out').value) $('archive-out').placeholder = defaultOut(); };

loadConfig();
initFromUrl();
renderSources();
